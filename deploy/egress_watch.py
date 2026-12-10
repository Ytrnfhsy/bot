#!/usr/bin/env python3
"""Незалежний журнал вихідних з'єднань агента Kru — «сторож» поверх нього, а не частина його коду.

Як це працює:
  * правила nftables (ядро Linux) пишуть у журнал ядра КОЖНЕ нове з'єднання, яке відкривають процеси Kru
    (systemd-сервіс kru.service і все, що він запускає: shell-команди, python, ssh…) та його Docker-контейнери
    (llama-server, SearXNG, пісочниця, HolosTTS) — у мережу, за межі цього комп'ютера;
  * сам агент цих правил не бачить і змінити не може: їх ставить root, а копія сторожа лежить у
    /usr/local/lib/kru-egress-watch/ (власник root), тож навіть якщо модель переписала б файли в репозиторії,
    сторож працює далі. Важливо лише, щоб у користувача, від якого працює Kru, не було sudo без пароля;
  * у systemd-сервіса при кожному перезапуску нова cgroup, тому фоновий процес-сторож (kru-egress-watch.service)
    щосекунди перевіряє її й переставляє правила — у системному журналі видно кожне «переозброєння»;
  * сторож також записує DNS-відповіді (resolvectl monitor, systemd-resolved): «sinoptik.ua → 188.114.97.0».
    Тоді у звіті видно справжню назву сайту, навіть коли він схований за Cloudflare чи іншим CDN, де за однією
    адресою — тисячі сайтів (зворотний DNS там нічого не каже);
  * звіт розбирає журнал ядра: куди, скільки разів, коли, і позначає адреси як локальні / очікувані / пошук /
    невідомі.

Тільки стандартна бібліотека Python 3 — працює системним python3 від root.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

TABLE = "kru_audit"
PREFIX = "KRU-EGRESS"
DNS_TAG = "DNS-ANSWER"
INSTALL_DIR = Path("/usr/local/lib/kru-egress-watch")
UNIT_PATH = Path("/etc/systemd/system/kru-egress-watch.service")
CGROUP_ROOT = Path("/sys/fs/cgroup")
ALLOW_FILE = "~/.config/kru-egress-allow.txt"

# Куди Kru ходить у звичайній роботі (для звіту: ✅ очікувано). Решта — ❓, варто глянути, що це було.
# Веб-пошук і відкриття сторінок, які ти сам просив, теж будуть ❓ — звір час із тим, що просив у чаті.
DEFAULT_ALLOW = {
    "Telegram-бот": ["api.telegram.org", "149.154.160.0/20", "91.108.4.0/22", "91.108.8.0/22", "91.108.12.0/22",
                     "91.108.16.0/22", "91.108.56.0/22", "95.161.64.0/20", "2001:67c:4e8::/48", "2001:b28:f23d::/48"],
    "пошук DuckDuckGo": ["duckduckgo.com", "html.duckduckgo.com", "lite.duckduckgo.com", ".duckduckgo.com"],
    "моделі (Hugging Face)": ["huggingface.co", ".huggingface.co", ".hf.co"],
    "GitHub (оновлення)": ["github.com", ".github.com", ".githubusercontent.com"],
    "пакети Python": ["pypi.org", "files.pythonhosted.org"],
    "образи Docker": [".docker.io", ".docker.com", "ghcr.io", ".ghcr.io"],
    # рушії, які опитує SearXNG (Кру шукає через нього — один запит розлітається на кілька рушіїв одразу)
    "рушій пошуку": [".google.com", ".1e100.net", ".bing.com", ".brave.com", ".wikipedia.org", ".wikimedia.org",
                     ".wikidata.org", ".qwant.com", ".startpage.com", ".mojeek.com", ".yahoo.com"],
}


# ── правила nftables ──────────────────────────────────────────────────────────────────────────────

def find_cgroups(uid: int, match: str, root: Path = CGROUP_ROOT) -> list[tuple[str, int]]:
    """Cgroup-и сервісів і програм користувача, в назві яких є match (kru.service, app-…kru…-1234.scope).
    Повертає [(шлях від кореня cgroup, inode)] — inode змінюється, коли сервіс перезапускається."""
    base = root / "user.slice" / f"user-{uid}.slice"
    rx = re.compile(match, re.IGNORECASE)
    found = []
    if not base.is_dir():
        return found
    for dirpath, dirnames, _files in os.walk(base):
        name = os.path.basename(dirpath)
        if name.endswith((".service", ".scope")) and rx.search(name) and dirpath != str(base):
            found.append((os.path.relpath(dirpath, root), os.stat(dirpath).st_ino))
            dirnames[:] = []  # усе вкладене вже в цій cgroup
    return sorted(found)


def tag_for(cgroup_path: str) -> str:
    """Коротка мітка для журналу: kru.service, app-kru_x2drobot-123.scope (без небезпечних символів)."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", cgroup_path.rsplit("/", 1)[-1])[:48]


def build_ruleset(cgroups: list[str], whole_uid: int | None = None) -> str:
    """Текст для `nft -f -`: лише журналювання (policy accept) — сторож нічого не блокує й не змінює."""
    out = ['oifname "lo" return']
    for path in cgroups:
        level = path.count("/") + 1
        out.append(f'socket cgroupv2 level {level} "{path}" ct state new '
                   f'log prefix "{PREFIX} {tag_for(path)}: " level info')
    if whole_uid is not None:
        out.append(f'meta skuid {whole_uid} ct state new log prefix "{PREFIX} uid{whole_uid}: " level info')
    fwd = [f'iifname "docker0" oifname != "docker0" ct state new log prefix "{PREFIX} docker: " level info',
           f'iifname "br-*" oifname != "br-*" ct state new log prefix "{PREFIX} docker: " level info']
    body = "\n".join(f"    {r}" for r in out)
    fbody = "\n".join(f"    {r}" for r in fwd)
    return (f"table inet {TABLE}\nflush table inet {TABLE}\ntable inet {TABLE} {{\n"
            f"  chain egress_out {{\n    type filter hook output priority 0; policy accept;\n{body}\n  }}\n"
            f"  chain egress_fwd {{\n    type filter hook forward priority 0; policy accept;\n{fbody}\n  }}\n}}\n")


def nft_apply(text: str) -> tuple[bool, str]:
    r = subprocess.run(["nft", "-f", "-"], input=text, capture_output=True, text=True)
    return r.returncode == 0, r.stderr.strip()


def syslog(msg: str) -> None:
    print(msg, flush=True)  # у сервісі stdout — це системний журнал (journalctl -u kru-egress-watch)


def arm(uid: int, match: str, whole_user: bool) -> list[tuple[str, int]]:
    cgs = find_cgroups(uid, match)
    paths = [p for p, _ in cgs]
    ok, err = nft_apply(build_ruleset(paths, uid if whole_user else None))
    if not ok and paths:  # якийсь шлях nft не прийняв (дивні символи) — ставимо, що можна, і кажемо про це
        good = [p for p in paths if nft_apply(build_ruleset([p]))[0]]
        ok, err2 = nft_apply(build_ruleset(good, uid if whole_user else None))
        syslog(f"⚠ не вдалось стежити за: {sorted(set(paths) - set(good))} ({err})")
        err = err2
    if not ok:
        syslog(f"⚠ nft: {err}")
    names = ", ".join(tag_for(p) for p in paths) or "— (Kru зараз не запущений; Docker стежиться)"
    syslog(f"правила оновлено, стежу за: {names}")
    return cgs


# ── DNS-відповіді (systemd-resolved) ──────────────────────────────────────────────────────────────

Q_RX = re.compile(r"\bQ:\s*(\S+?)\.?\s+IN\s+(?:A|AAAA)\b")
A_RX = re.compile(r"\bA:\s*(\S+?)\.?\s+IN\s+(?:A|AAAA)\s+(\S+)")


def norm_ip(text: str) -> str | None:
    try:
        return str(ipaddress.ip_address(text.strip()))
    except ValueError:
        return None


class MonitorParser:
    """Вивід `resolvectl monitor` → пари (IP, ім'я, яке питали). Для CNAME-ланцюжка береться саме те ім'я,
    яке запитала програма (sinoptik.ua), а не проміжне (sinoptik.ua.cdn.cloudflare.net)."""

    def __init__(self) -> None:
        self.question: str | None = None

    def feed(self, line: str) -> list[tuple[str, str]]:
        m = Q_RX.search(line)
        if m:
            self.question = m.group(1).lower()
            return []
        m = A_RX.search(line)
        if m:
            ip = norm_ip(m.group(2))
            if ip:
                return [(ip, (self.question or m.group(1)).lower())]
        return []


def dns_watch(stop: threading.Event | None = None) -> None:
    """Фоновий потік сторожа: кожна нова пара «IP → ім'я» — рядком у журнал сервісу (без повторів щогодини)."""
    logged: dict[tuple[str, str], float] = {}
    warned = False
    while not (stop and stop.is_set()):
        try:
            p = subprocess.Popen(["resolvectl", "monitor"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True)
        except OSError as e:
            p, err = None, str(e)
        got = False
        if p:
            parser = MonitorParser()
            for line in p.stdout:
                for ip, name in parser.feed(line):
                    got = True
                    now = time.monotonic()
                    if now - logged.get((ip, name), -1e9) > 3600:
                        logged[(ip, name)] = now
                        print(f"{DNS_TAG} {ip} {name}", flush=True)
                if len(logged) > 50000:
                    logged.clear()
            err = (p.stderr.read() or "").strip() if not got else ""
            p.wait()
        if not warned and not got:
            syslog(f"⚠ DNS-імена недоступні ({err or 'resolvectl monitor завершився'}) — у звіті буде лише "
                   "зворотний DNS. Потрібен systemd-resolved (у Fedora — типово).")
            warned = True
        time.sleep(30)


def cmd_daemon(a) -> int:
    threading.Thread(target=dns_watch, daemon=True).start()
    last = None
    while True:
        cur = find_cgroups(a.uid, a.match)
        if cur != last or subprocess.run(["nft", "list", "table", "inet", TABLE],
                                          capture_output=True).returncode != 0:
            last = arm(a.uid, a.match, a.whole_user)
        time.sleep(a.interval)


def need_root() -> None:
    if os.geteuid() != 0:
        sys.exit("Потрібні права root: запусти через deploy/egress-watch.sh (він сам попросить sudo).")


def cmd_start(a) -> int:
    need_root()
    if not shutil.which("nft"):
        sys.exit("Немає nft. Fedora: sudo dnf install nftables")
    INSTALL_DIR.mkdir(parents=True, exist_ok=True)
    dst = INSTALL_DIR / "egress_watch.py"
    shutil.copyfile(__file__, dst)
    os.chmod(dst, 0o755)
    os.chown(INSTALL_DIR, 0, 0)
    os.chown(dst, 0, 0)
    flags = f"--uid {a.uid} --match '{a.match}'" + (" --whole-user" if a.whole_user else "")
    UNIT_PATH.write_text(
        "[Unit]\nDescription=Kru egress watch (незалежний журнал вихідних з'єднань агента Kru)\n"
        "After=network.target\n\n[Service]\nType=simple\n"
        f"ExecStart=/usr/bin/python3 -I {dst} daemon {flags}\n"
        f"ExecStopPost=-/usr/sbin/nft delete table inet {TABLE}\n"
        "Restart=always\nRestartSec=2\n\n[Install]\nWantedBy=multi-user.target\n")
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", "--now", "kru-egress-watch.service"], check=True)
    subprocess.run(["systemctl", "restart", "kru-egress-watch.service"], check=True)  # нова версія сторожа
    time.sleep(1.5)
    print("Сторож працює (і запускатиметься сам після перезавантаження).\n"
          "  Наживо:  deploy/egress-watch.sh follow\n  Звіт:    deploy/egress-watch.sh report --since today")
    return cmd_status(a)


def cmd_stop(a) -> int:
    need_root()
    subprocess.run(["systemctl", "disable", "--now", "kru-egress-watch.service"], capture_output=True)
    subprocess.run(["nft", "delete", "table", "inet", TABLE], capture_output=True)
    UNIT_PATH.unlink(missing_ok=True)
    subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
    print("Сторожа зупинено, правила прибрано. Уже записаний журнал лишається (report працює далі).")
    return 0


def cmd_status(a) -> int:
    act = subprocess.run(["systemctl", "is-active", "kru-egress-watch.service"], capture_output=True, text=True)
    print(f"Сервіс-сторож: {act.stdout.strip() or 'невідомо'}")
    r = subprocess.run(["nft", "list", "table", "inet", TABLE], capture_output=True, text=True)
    if r.returncode != 0:
        print("Правил немає (сторож вимкнений)" + (" — або потрібен sudo, щоб їх побачити." if os.geteuid() else "."))
        return 1
    rules = [ln.strip() for ln in r.stdout.splitlines() if "log prefix" in ln]
    print(f"Правил журналювання: {len(rules)}")
    for ln in rules:
        m = re.search(r'prefix "KRU-EGRESS ([^:]+):', ln)
        print(f"  • {m.group(1) if m else ln}")
    found = find_cgroups(a.uid, a.match)
    print("Знайдено процеси Kru: " + (", ".join(tag_for(p) for p, _ in found) or "немає (агент не запущений?)"))
    return 0


# ── розбір журналу і звіт ─────────────────────────────────────────────────────────────────────────

LINE = re.compile(r"KRU-EGRESS (?P<tag>[^:\s]+): (?P<fields>.*)")
KV = re.compile(r"(\w+)=(\S*)")


@dataclass
class Conn:
    when: datetime | None
    tag: str
    src: str
    dst: str
    dport: int | None
    proto: str
    iface_in: str = ""


def parse_time(line: str) -> datetime | None:
    first = line.split(" ", 1)[0]
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z"):
        try:
            return datetime.strptime(first, fmt)
        except ValueError:
            pass
    return None


DNS_LINE = re.compile(DNS_TAG + r" (\S+) (\S+)\s*$")


class DnsMap:
    """IP → які імена на нього вказували й коли (з журналу сторожа)."""

    def __init__(self) -> None:
        self.by_ip: dict[str, list[tuple[datetime | None, str]]] = defaultdict(list)

    def feed(self, line: str) -> bool:
        m = DNS_LINE.search(line)
        if not m:
            return False
        ip = norm_ip(m.group(1))
        if ip:
            self.by_ip[ip].append((parse_time(line), m.group(2)))
        return bool(ip)

    def name_for(self, ip: str, when: datetime | None = None) -> str | None:
        """Ім'я, яке програма запитала перед цим з'єднанням (за однією адресою CDN бувають різні сайти)."""
        items = self.by_ip.get(norm_ip(ip) or ip)
        if not items:
            return None
        if when is not None:
            before = [(t, n) for t, n in items if t is not None and t.timestamp() <= when.timestamp() + 5]
            if before:
                return max(before, key=lambda x: x[0].timestamp())[1]
        return items[-1][1]


def parse_line(line: str) -> Conn | None:
    """Рядок журналу ядра (journalctl -k -o short-iso, dmesg, /var/log/messages) → з'єднання."""
    m = LINE.search(line)
    if not m:
        return None
    kv = dict(KV.findall(m.group("fields")))
    if "DST" not in kv:
        return None
    when = parse_time(line)
    try:
        dport = int(kv["DPT"]) if kv.get("DPT") else None
    except ValueError:
        dport = None
    return Conn(when, m.group("tag"), kv.get("SRC", ""), kv["DST"], dport, kv.get("PROTO", "?"), kv.get("IN", ""))


@dataclass
class Allow:
    names: dict[str, str] = field(default_factory=dict)  # хост або .суфікс → мітка
    nets: list[tuple[ipaddress._BaseNetwork, str]] = field(default_factory=list)

    def add(self, label: str, item: str) -> None:
        item = item.strip().lower()
        if not item:
            return
        try:
            self.nets.append((ipaddress.ip_network(item, strict=False), label))
        except ValueError:
            self.names[item] = label

    def by_name(self, host: str) -> str | None:
        host = host.lower().rstrip(".")
        if host in self.names:
            return self.names[host]
        for k, label in self.names.items():
            if k.startswith(".") and (host.endswith(k) or host == k[1:]):
                return label
        return None

    def by_ip(self, ip: str) -> str | None:
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return None
        for net, label in self.nets:
            if a.version == net.version and a in net:
                return label
        return None


def load_allow(path: str | None) -> Allow:
    """Типовий список + твій файл (~/.config/kru-egress-allow.txt): рядки «хост», «.суфікс», «CIDR»,
    можна з міткою: «мій NAS = 100.64.0.5»."""
    al = Allow()
    for label, items in DEFAULT_ALLOW.items():
        for it in items:
            al.add(label, it)
    p = Path(os.path.expanduser(path or ALLOW_FILE))
    if p.is_file():
        for raw in p.read_text(encoding="utf-8").splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            label, _, item = line.rpartition("=")
            al.add(label.strip() or "твій список", item)
    return al


def classify(ip: str, host: str | None, allow: Allow, resolved: dict[str, str], who: str = "") -> tuple[str, str]:
    """→ (local | allowed | search | unknown, пояснення)."""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return "unknown", "дивна адреса"
    if a.is_loopback:
        return "local", "цей комп'ютер"
    if a.is_private or a.is_link_local or (a.version == 4 and a in ipaddress.ip_network("100.64.0.0/10")):
        label = allow.by_ip(ip)
        return "local", label or "локальна мережа / VPN"
    if a.is_multicast:
        return "local", "мультикаст у локальній мережі"
    label = allow.by_ip(ip) or (allow.by_name(host) if host else None) or resolved.get(ip)
    if label:
        return "allowed", label
    if "searxng" in who.lower():  # SearXNG сам сторінок не відкриває — лише опитує рушії пошуку
        return "search", "рушій пошуку через SearXNG (Кру щось шукав)"
    return "unknown", "невідомо — звір із тим, що ти просив Kru в цей час"


def resolve_allowed(allow: Allow) -> dict[str, str]:
    """IP-адреси точних хостів зі списку (на випадок, коли зворотний DNS мовчить: CDN, хмари)."""
    out: dict[str, str] = {}

    def one(item):
        host, label = item
        try:
            for info in socket.getaddrinfo(host, None):
                out[info[4][0]] = label
        except OSError:
            pass

    names = [(h, lab) for h, lab in allow.names.items() if not h.startswith(".")]
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(one, names))
    return out


def reverse_dns(ips: list[str], timeout: float = 2.0) -> dict[str, str]:
    socket.setdefaulttimeout(timeout)
    out: dict[str, str] = {}

    def one(ip):
        try:
            out[ip] = socket.gethostbyaddr(ip)[0]
        except (OSError, UnicodeError):
            pass

    with ThreadPoolExecutor(16) as ex:
        list(ex.map(one, ips))
    return out


def docker_names() -> dict[str, str]:
    """IP контейнера → ім'я (щоб у звіті було «searxng», а не 172.18.0.3). Без доступу до Docker — порожньо."""
    if not shutil.which("docker"):
        return {}
    try:
        ids = subprocess.run(["docker", "ps", "-q"], capture_output=True, text=True, timeout=10).stdout.split()
        if not ids:
            return {}
        r = subprocess.run(["docker", "inspect", "-f",
                            "{{.Name}} {{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}", *ids],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return {}
    out = {}
    for line in r.stdout.splitlines():
        name, *ips = line.split()
        for ip in ips:
            out[ip] = name.lstrip("/")
    return out


def who_of(c: Conn, containers: dict[str, str]) -> str:
    return f"docker: {containers.get(c.src, c.src)}" if c.tag == "docker" else c.tag


def aggregate(conns: list[Conn], containers: dict[str, str] | None = None,
              dns: DnsMap | None = None) -> dict[str, dict]:
    """Хто (сервіс / контейнер) → (адреса, ім'я з DNS, порт, протокол) → кількість, перший і останній раз."""
    containers = containers or {}
    out: dict[str, dict] = defaultdict(dict)
    for c in conns:
        who = who_of(c, containers)
        key = (c.dst, dns.name_for(c.dst, c.when) if dns else None, c.dport, c.proto)
        e = out[who].setdefault(key, {"count": 0, "first": c.when, "last": c.when})
        e["count"] += 1
        if c.when and (e["first"] is None or c.when < e["first"]):
            e["first"] = c.when
        if c.when and (e["last"] is None or c.when > e["last"]):
            e["last"] = c.when
    return out


ICON = {"local": "🏠", "allowed": "✅", "search": "🔎", "unknown": "❓"}
PORTS = {53: "DNS", 80: "HTTP", 443: "HTTPS", 22: "SSH", 853: "DoT", 123: "NTP", 25: "SMTP", 587: "SMTP"}


def fmt_time(d: datetime | None) -> str:
    return d.strftime("%d.%m %H:%M:%S") if d else "?"


def show_addr(dst: str, dns_name: str | None, rdns: str | None) -> str:
    """sinoptik.ua [188.114.97.0] — назва з DNS головніша; інакше адреса (зворотний DNS)."""
    if dns_name:
        return f"{dns_name} [{dst}]"
    return f"{dst}{f' ({rdns})' if rdns else ''}"


def build_report(conns: list[Conn], allow: Allow, names: dict[str, str], resolved: dict[str, str],
                 containers: dict[str, str] | None = None, dns: DnsMap | None = None) -> tuple[str, list[dict]]:
    agg = aggregate(conns, containers, dns)
    lines, rows = [], []
    unknown = 0
    for who in sorted(agg):
        lines.append(f"\n▶ {who}")
        items = sorted(agg[who].items(), key=lambda kv: (-kv[1]["count"], kv[0][0]))
        for (dst, dns_name, dport, proto), e in items:
            host = dns_name or names.get(dst)
            kind, why = classify(dst, host, allow, resolved, who)
            unknown += kind == "unknown"
            port = f"{proto} {dport}" + (f" ({PORTS[dport]})" if dport in PORTS else "") if dport else proto
            span = fmt_time(e["first"]) if e["first"] == e["last"] else f"{fmt_time(e['first'])} – {fmt_time(e['last'])}"
            lines.append(f"  {ICON[kind]} {show_addr(dst, dns_name, names.get(dst))}  {port}  ×{e['count']}  {span}  — {why}")
            rows.append({"who": who, "dst": dst, "host": host, "dns_name": dns_name, "port": dport, "proto": proto, "count": e["count"],
                         "first": e["first"].isoformat() if e["first"] else None,
                         "last": e["last"].isoformat() if e["last"] else None, "kind": kind, "why": why})
    total = sum(len(v) for v in agg.values())
    head = f"Вихідні з'єднання Kru: {len(conns)} нових з'єднань, {total} різних адрес, невідомих: {unknown}"
    if not conns:
        head = ("Записів немає: або Kru нікуди не ходив, або сторож не був увімкнений "
                "(deploy/egress-watch.sh status), або журнал читається без sudo не повністю.")
    legend = ("\n\n🏠 локально   ✅ очікувано (Telegram, пошук, оновлення, твій список)   🔎 рушій пошуку через SearXNG"
              "   ❓ невідомо — варто глянути\nНазва сайту [адреса] — з DNS-запиту перед з'єднанням; адреса (назва) — "
              "зворотний DNS.")
    return head + "".join("\n" + ln for ln in lines) + (legend if conns else ""), rows


def read_journal(since: str | None, until: str | None) -> list[str]:
    cmd = ["journalctl", "-k", "-o", "short-iso", "--no-pager", "-g", PREFIX]
    if since:
        cmd += ["--since", since]
    if until:
        cmd += ["--until", until]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode not in (0, 1) and not r.stdout:
        sys.exit(f"journalctl: {r.stderr.strip()} — спробуй через sudo.")
    return r.stdout.splitlines()


def read_dns_journal(follow: bool = False) -> list[str] | subprocess.Popen:
    cmd = ["journalctl", "-u", "kru-egress-watch", "-o", "short-iso", "--no-pager", "-g", DNS_TAG]
    if follow:
        return subprocess.Popen(cmd + ["-f", "-n", "0"], stdout=subprocess.PIPE, text=True)
    r = subprocess.run(cmd + ["-n", "200000"], capture_output=True, text=True)
    return r.stdout.splitlines()


def cmd_report(a) -> int:
    if a.file:
        lines = Path(a.file).read_text(errors="replace").splitlines()
        dns_lines = lines
    else:
        lines = read_journal(a.since, a.until)
        dns_lines = read_dns_journal()
    conns = [c for c in map(parse_line, lines) if c]
    dns = DnsMap()
    for line in dns_lines:
        dns.feed(line)
    allow = load_allow(a.allow)
    ips = sorted({c.dst for c in conns if not dns.name_for(c.dst)})
    names = {} if a.no_dns else reverse_dns(ips)
    resolved = {} if a.no_dns else resolve_allowed(allow)
    text, rows = build_report(conns, allow, names, resolved, docker_names(), dns)
    print(json.dumps(rows, ensure_ascii=False, indent=2) if a.json else text)
    return 2 if a.strict and any(r["kind"] == "unknown" for r in rows) else 0


def cmd_follow(a) -> int:
    """Наживо: кожне нове з'єднання одним рядком, щойно воно сталося (з назвою сайту з DNS, якщо є)."""
    allow = load_allow(a.allow)
    resolved = {} if a.no_dns else resolve_allowed(allow)
    containers = docker_names()
    dns = DnsMap()
    for line in read_dns_journal()[-20000:]:
        dns.feed(line)

    def tail_dns():
        try:
            with read_dns_journal(follow=True) as p:
                for line in p.stdout:
                    dns.feed(line)
        except OSError:
            pass

    threading.Thread(target=tail_dns, daemon=True).start()
    cmd = ["journalctl", "-k", "-f", "-n", "0", "-o", "short-iso", "--no-pager", "-g", PREFIX]
    print("Стежу за вихідними з'єднаннями Kru (Ctrl+C — вийти)…", flush=True)
    rdns: dict[str, str] = {}
    try:
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True) as p:
            for line in p.stdout:
                c = parse_line(line)
                if not c:
                    continue
                name = dns.name_for(c.dst, c.when)
                for _ in range(5):  # DNS-відповідь могла записатись на мить пізніше за з'єднання
                    if name:
                        break
                    time.sleep(0.1)
                    name = dns.name_for(c.dst, c.when)
                if not name and not a.no_dns and c.dst not in rdns:
                    rdns.update(reverse_dns([c.dst]) or {c.dst: ""})
                host = name or rdns.get(c.dst) or None
                who = who_of(c, containers)
                kind, why = classify(c.dst, host, allow, resolved, who)
                port = f"{c.proto} {c.dport}" if c.dport else c.proto
                print(f"{fmt_time(c.when or datetime.now())}  {ICON[kind]} {who} → "
                      f"{show_addr(c.dst, name, rdns.get(c.dst))} {port} — {why}", flush=True)
    except KeyboardInterrupt:
        pass
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="egress-watch", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    uid = int(os.environ.get("SUDO_UID", os.getuid()))
    for name in ("start", "stop", "status", "daemon"):
        s = sub.add_parser(name)
        s.add_argument("--uid", type=int, default=uid, help="користувач, від якого працює Kru")
        s.add_argument("--match", default="kru", help="regex назви сервісу/програми (типово: kru)")
        s.add_argument("--whole-user", action="store_true",
                       help="журналювати ВСІ з'єднання користувача (і браузера теж — дуже багато записів)")
        s.add_argument("--interval", type=float, default=1.0)
    for name in ("report", "follow"):
        s = sub.add_parser(name)
        s.add_argument("--allow", help=f"свій список дозволених (типово {ALLOW_FILE})")
        s.add_argument("--no-dns", action="store_true", help="не робити зворотний DNS")
        if name == "report":
            s.add_argument("--since", default="today", help="з якого часу (journalctl: today, '2 hours ago', …)")
            s.add_argument("--until")
            s.add_argument("--file", help="розібрати збережений журнал замість journalctl")
            s.add_argument("--json", action="store_true")
            s.add_argument("--strict", action="store_true", help="код виходу 2, якщо є невідомі адреси")
    a = ap.parse_args(argv)
    return {"start": cmd_start, "stop": cmd_stop, "status": cmd_status, "daemon": cmd_daemon,
            "report": cmd_report, "follow": cmd_follow}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
