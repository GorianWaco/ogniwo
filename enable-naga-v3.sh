#!/usr/bin/env bash
# Daje grupie openrazer dostęp do hidraw Naga V3 Pro (1532:00e7 / 00e8).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RULE_SRC="${ROOT}/udev/99-ogniwo-naga-v3.rules"
RULE_DST="/etc/udev/rules.d/99-ogniwo-naga-v3.rules"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Potrzebny root: sudo $0" >&2
  exit 1
fi
if [[ ! -f "$RULE_SRC" ]]; then
  echo "Brak pliku $RULE_SRC" >&2
  exit 1
fi

install -m 644 "$RULE_SRC" "$RULE_DST"
udevadm control --reload-rules
udevadm trigger --subsystem-match=hidraw --action=change
echo "Reguła udev zapisana. Ogniwo może czytać baterię Naga V3 Pro."
