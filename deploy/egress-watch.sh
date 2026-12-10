#!/usr/bin/env bash
# Незалежний журнал вихідних з'єднань агента Kru (nftables + журнал ядра; сам Kru на нього не впливає).
#   deploy/egress-watch.sh start            — увімкнути сторожа (sudo; працює й після перезавантаження)
#   deploy/egress-watch.sh follow           — дивитись наживо: кожне нове з'єднання Kru одним рядком
#   deploy/egress-watch.sh report           — звіт за сьогодні (--since "2 hours ago", --json, --strict)
#   deploy/egress-watch.sh status           — чи працює і за чим стежить
#   deploy/egress-watch.sh stop             — вимкнути й прибрати правила (журнал лишається)
# Свій список очікуваних адрес: ~/.config/kru-egress-allow.txt (рядки «мітка = хост | .суфікс | CIDR»).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cmd="${1:-status}"
case "${cmd}" in
  start|stop|status|daemon)
    exec sudo python3 -I "${HERE}/egress_watch.py" "$@" ;;
  report|follow)
    # журнал ядра без sudo читає лише користувач із групи wheel / systemd-journal / adm
    if journalctl -k -n 1 -q >/dev/null 2>&1 && [[ -n "$(journalctl -k -n 1 -q 2>/dev/null)" ]]; then
      exec python3 -I "${HERE}/egress_watch.py" "$@"
    fi
    exec sudo python3 -I "${HERE}/egress_watch.py" "$@" ;;
  *)
    sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'; exit 1 ;;
esac
