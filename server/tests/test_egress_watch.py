"""deploy/egress_watch.py — незалежний журнал вихідних з'єднань: правила nftables, розбір журналу ядра, звіт."""

import importlib.util
import os
import sys
from pathlib import Path

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
spec = importlib.util.spec_from_file_location("kru_egress_watch", DEPLOY / "egress_watch.py")
ew = importlib.util.module_from_spec(spec)
sys.modules["kru_egress_watch"] = ew  # dataclasses шукають модуль за назвою
spec.loader.exec_module(ew)

KRU = ("2026-12-10T09:01:02+0200 fedora kernel: KRU-EGRESS kru.service: IN= OUT=wlp3s0 SRC=192.168.1.5 "
       "DST=149.154.167.220 LEN=60 TOS=0x00 PREC=0x00 TTL=64 ID=1 DF PROTO=TCP SPT=51234 DPT=443 WINDOW=64240 "
       "RES=0x00 SYN URGP=0 ")
KRU2 = KRU.replace("09:01:02", "09:30:00").replace("SPT=51234", "SPT=51300")
ODD = ("2026-12-10T10:12:00+0200 fedora kernel: KRU-EGRESS kru.service: IN= OUT=wlp3s0 SRC=192.168.1.5 "
       "DST=93.184.216.34 LEN=60 PROTO=TCP SPT=40000 DPT=8443 ")
DOCKER = ("2026-12-10T10:00:00+0200 fedora kernel: KRU-EGRESS docker: IN=br-1a2b OUT=wlp3s0 "
          "MAC=aa:bb SRC=172.18.0.3 DST=1.1.1.1 LEN=60 PROTO=UDP SPT=5353 DPT=53 LEN=40 ")
LAN = ("2026-12-10T10:05:00+0200 fedora kernel: KRU-EGRESS kru.service: IN= OUT=wlp3s0 SRC=192.168.1.5 "
       "DST=192.168.1.20 LEN=60 PROTO=TCP SPT=40001 DPT=22 ")


def test_parse_line():
    c = ew.parse_line(KRU)
    assert (c.tag, c.dst, c.dport, c.proto, c.src) == ("kru.service", "149.154.167.220", 443, "TCP", "192.168.1.5")
    assert c.when.hour == 9 and c.when.minute == 1
    d = ew.parse_line(DOCKER)
    assert (d.tag, d.dst, d.dport, d.proto, d.iface_in) == ("docker", "1.1.1.1", 53, "UDP", "br-1a2b")
    # dmesg без дати, ICMP без порту
    e = ew.parse_line("[ 123.456] KRU-EGRESS kru.service: IN= OUT=eth0 SRC=10.0.0.2 DST=8.8.8.8 PROTO=ICMP TYPE=8")
    assert e.when is None and e.dport is None and e.proto == "ICMP"
    assert ew.parse_line("fedora kernel: usb 1-1: new device") is None
    assert ew.parse_line("KRU-EGRESS kru.service: щось без адреси") is None


def test_classify_and_allowlist(tmp_path):
    f = tmp_path / "allow.txt"
    f.write_text("# мій сервер\nмій VPS = 45.33.32.0/24\n.example.org\n", encoding="utf-8")
    al = ew.load_allow(str(f))
    assert ew.classify("149.154.167.220", None, al, {}) == ("allowed", "Telegram-бот")
    assert ew.classify("45.33.32.5", None, al, {})[1] == "мій VPS"
    assert ew.classify("104.16.1.1", "cdn.example.org", al, {})[0] == "allowed"
    assert ew.classify("104.16.1.1", "server-1.huggingface.co", al, {})[1] == "моделі (Hugging Face)"
    assert ew.classify("104.16.1.1", "evil.com", al, {})[0] == "unknown"
    assert ew.classify("104.16.1.1", None, al, {"104.16.1.1": "GitHub (оновлення)"})[0] == "allowed"
    assert ew.classify("192.168.1.20", None, al, {})[0] == "local"
    assert ew.classify("100.90.1.2", None, al, {})[0] == "local"  # NetBird / Tailscale
    assert ew.classify("::1", None, al, {})[0] == "local"
    assert ew.classify("not-an-ip", None, al, {})[0] == "unknown"
    # «duckduckgo.com» підходить і під суфікс «.duckduckgo.com», а схожий домен — ні
    assert ew.classify("104.16.1.9", "notduckduckgo.com", al, {})[0] == "unknown"


def test_report_groups_and_flags_unknown():
    conns = [ew.parse_line(x) for x in (KRU, KRU2, ODD, DOCKER, LAN)]
    al = ew.load_allow("/nonexistent")
    text, rows = ew.build_report(conns, al, {"149.154.167.220": "api.telegram.org"}, {}, {"172.18.0.3": "searxng"})
    tg = next(r for r in rows if r["dst"] == "149.154.167.220")
    assert tg["count"] == 2 and tg["kind"] == "allowed" and tg["first"] < tg["last"]
    assert next(r for r in rows if r["dst"] == "93.184.216.34")["kind"] == "unknown"
    assert next(r for r in rows if r["dst"] == "192.168.1.20")["kind"] == "local"
    sx = next(r for r in rows if r["dst"] == "1.1.1.1")
    assert sx["who"] == "docker: searxng" and sx["kind"] == "search"  # SearXNG лише опитує рушії пошуку
    assert "невідомих: 1" in text  # лише 93.184.216.34 від самого Kru
    assert "▶ kru.service" in text and "api.telegram.org" in text and "×2" in text
    empty, _ = ew.build_report([], al, {}, {})
    assert "Записів немає" in empty


def test_report_cli_from_file(tmp_path, capsys):
    log = tmp_path / "kern.log"
    log.write_text("\n".join([KRU, ODD, "сміття"]), encoding="utf-8")
    rc = ew.main(["report", "--file", str(log), "--no-dns", "--strict", "--allow", "/nonexistent"])
    out = capsys.readouterr().out
    assert rc == 2 and "93.184.216.34" in out and "❓" in out
    rc = ew.main(["report", "--file", str(log), "--no-dns", "--json", "--allow", "/nonexistent"])
    assert rc == 0 and '"kind": "unknown"' in capsys.readouterr().out


def test_ruleset_only_logs():
    path = "user.slice/user-1000.slice/user@1000.service/app.slice/kru.service"
    rs = ew.build_ruleset([path])
    assert f'socket cgroupv2 level 5 "{path}"' in rs and 'log prefix "KRU-EGRESS kru.service: "' in rs
    assert "policy accept" in rs and "drop" not in rs and "reject" not in rs  # сторож нічого не блокує
    assert 'oifname "lo" return' in rs and 'iifname "br-*"' in rs
    assert rs.startswith("table inet kru_audit\nflush table inet kru_audit\n")  # атомарна заміна
    assert "skuid" not in rs and "meta skuid 1000" in ew.build_ruleset([], 1000)
    assert ew.tag_for("user.slice/x/app-gnome-kru\\x2drobot-42.scope") == "app-gnome-kru_x2drobot-42.scope"


def test_find_cgroups(tmp_path):
    base = tmp_path / "user.slice" / "user-1000.slice" / "user@1000.service"
    for d in ("app.slice/kru.service", "app.slice/kru.service/sub", "app.slice/firefox.scope",
              "app.slice/app-gnome-Kru\\x2drobot-7.scope", "session.slice/pipewire.service"):
        (base / d).mkdir(parents=True)
    found = ew.find_cgroups(1000, "kru", tmp_path)
    paths = [p for p, _ in found]
    assert paths == sorted([
        os.path.join("user.slice/user-1000.slice/user@1000.service/app.slice", "app-gnome-Kru\\x2drobot-7.scope"),
        "user.slice/user-1000.slice/user@1000.service/app.slice/kru.service"])
    assert all(isinstance(i, int) for _, i in found)
    assert ew.find_cgroups(1001, "kru", tmp_path) == []


MONITOR = """→ Q: sinoptik.ua IN A

← S: success
← A: sinoptik.ua IN CNAME sinoptik.ua.cdn.cloudflare.net
← A: sinoptik.ua.cdn.cloudflare.net IN A 188.114.97.0
← A: sinoptik.ua.cdn.cloudflare.net IN A 188.114.96.0
→ Q: api.telegram.org IN AAAA
← S: success
← A: api.telegram.org IN AAAA 2001:67c:4e8:f004:0:0:0:9
"""


def test_monitor_parser_takes_asked_name():
    mp = ew.MonitorParser()
    pairs = [x for line in MONITOR.splitlines() for x in mp.feed(line)]
    assert pairs == [("188.114.97.0", "sinoptik.ua"), ("188.114.96.0", "sinoptik.ua"),
                     ("2001:67c:4e8:f004::9", "api.telegram.org")]


def test_dns_names_split_shared_cdn_address():
    """За однією адресою Cloudflare — різні сайти: у звіті кожен окремо, з тим іменем, яке питали перед з'єднанням."""
    dns = ew.DnsMap()
    for line in ["2026-12-10T15:27:37+0200 fedora python3[1]: DNS-ANSWER 188.114.97.0 sinoptik.ua",
                 "2026-12-10T15:40:00+0200 fedora python3[1]: DNS-ANSWER 188.114.97.0 meteo.example",
                 "сміття DNS-ANSWER не-адреса x"]:
        dns.feed(line)
    cf = KRU.replace("149.154.167.220", "188.114.97.0")
    c1 = ew.parse_line(cf.replace("09:01:02", "15:27:38"))
    c2 = ew.parse_line(cf.replace("09:01:02", "15:41:00"))
    assert dns.name_for("188.114.97.0", c1.when) == "sinoptik.ua"
    assert dns.name_for("188.114.97.0", c2.when) == "meteo.example"
    assert dns.name_for("188.114.97.0") == "meteo.example" and dns.name_for("8.8.8.8") is None
    text, rows = ew.build_report([c1, c2], ew.load_allow("/nonexistent"), {}, {}, {}, dns)
    assert sorted(r["dns_name"] for r in rows) == ["meteo.example", "sinoptik.ua"]
    assert "sinoptik.ua [188.114.97.0]" in text
    # відомий рушій за ім'ям із DNS — ✅
    dns.feed("2026-12-10T15:42:00+0200 h p: DNS-ANSWER 142.250.120.102 www.google.com")
    g = ew.parse_line(cf.replace("188.114.97.0", "142.250.120.102").replace("09:01:02", "15:42:01"))
    _, rows = ew.build_report([g], ew.load_allow("/nonexistent"), {}, {}, {}, dns)
    assert rows[0]["kind"] == "allowed" and rows[0]["why"] == "рушій пошуку"
