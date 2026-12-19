#!/usr/bin/env bash
# Ein-Befehl-Installer für tragbare Raspberry Pi Zero 2 W Funk-Einheiten (oder Dual-USB Box)
#
# Beispiele:
#   Einheit 1 (Papa):    bash install_pi.sh --role papa --child-name "Mia"
#   Einheit 2 (Tochter): bash install_pi.sh --role kind --child-name "Mia"
#
# Optional:
#   --wifi-mode auto    (Standard: nutzt zu Hause das Heim-WLAN & schaltet unterwegs automatisch auf Direkt-Funk um!)
#   --wifi-mode direct  (Immer direkte 1-zu-1 Funkverbindung zwischen beiden Einheiten, auch zu Hause)
#   --wifi-mode skip    (WLAN-Einstellungen nicht anfassen)
#   --wifi-pass "..."   (Eigenes WPA2-Passwort für das Direkt-Funknetz, mind. 8 Zeichen)
#   --dual-usb          (Klassischer 1-Box-Modus: beide Headsets stecken am selben Pi)
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN_USER="${SUDO_USER:-$(whoami)}"
TOPOLOGY="portable"
ROLE="papa"
WIFI_MODE="auto"
WIFI_SSID="Jabra-Funkbox"
WIFI_PASS="Funkspiel2026!"
CHILD_NAME=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --role)
      ROLE="${2:-papa}"
      shift 2
      ;;
    --dual-usb)
      TOPOLOGY="dual-usb"
      WIFI_MODE="skip"
      shift 1
      ;;
    --wifi-mode)
      WIFI_MODE="${2:-auto}"
      shift 2
      ;;
    --wifi-ssid)
      WIFI_SSID="${2:-Jabra-Funkbox}"
      shift 2
      ;;
    --wifi-pass)
      WIFI_PASS="${2:-Funkspiel2026!}"
      shift 2
      ;;
    --child-name)
      CHILD_NAME="${2:-}"
      shift 2
      ;;
    *)
      echo "Unbekannte Option: $1"
      echo "Aufruf: bash install_pi.sh --role [papa|kind] [--wifi-mode auto|direct|skip] [--child-name \"Name\"]"
      exit 1
      ;;
  esac
done

if [[ "$TOPOLOGY" == "portable" && "$ROLE" != "papa" && "$ROLE" != "kind" ]]; then
  echo "Fehler: --role muss 'papa' (Einheit 1) oder 'kind' (Einheit 2 mit Gehörschutz) sein."
  exit 1
fi

echo "============================================================"
echo " Jabra Funkspiel – Installation"
echo " Modus         : ${TOPOLOGY} $( [[ "$TOPOLOGY" == "portable" ]] && echo "(Rolle: ${ROLE})" || true )"
echo " WLAN-Funk     : ${WIFI_MODE} (SSID: ${WIFI_SSID})"
echo " Projektordner : ${PROJECT_DIR}"
echo "============================================================"

echo "[1/6] Installiere Audio-, HID- und deutsche Sprachpakete..."
sudo apt-get update -qq
sudo apt-get install -y \
  python3-numpy \
  python3-scipy \
  python3-alsaaudio \
  python3-evdev \
  alsa-utils \
  espeak-ng

if apt-cache show libttspico-utils >/dev/null 2>&1; then
  sudo apt-get install -y libttspico-utils || true
fi

echo "[2/6] Setze Gruppenrechte (audio, input, plugdev) & Jabra udev-Regeln..."
for grp in audio input plugdev; do
  if getent group "$grp" >/dev/null 2>&1; then
    sudo usermod -aG "$grp" "$RUN_USER" || true
  fi
done

sudo cp "${PROJECT_DIR}/udev/70-jabra-funkspiel.rules" /etc/udev/rules.d/70-jabra-funkspiel.rules
sudo udevadm control --reload-rules
sudo udevadm trigger --subsystem-match=hidraw || true
sudo udevadm trigger --subsystem-match=input || true

echo "[3/6] Schreibe Konfiguration (config.json) & prüfe Sprachdateien..."
/usr/bin/python3 - "$PROJECT_DIR/config.json" "$TOPOLOGY" "$ROLE" "$CHILD_NAME" <<'PY'
import json, sys
cfg_path, topology, role, child = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
with open(cfg_path, "r", encoding="utf-8") as f:
    cfg = json.load(f)
cfg["topology"] = topology
cfg["role"] = role
if child.strip():
    cfg["player_names"] = ["Papa", child.strip()]
with open(cfg_path, "w", encoding="utf-8") as f:
    json.dump(cfg, f, indent=2, ensure_ascii=False)
PY

if [[ -n "$CHILD_NAME" ]] || [[ ! -f "${PROJECT_DIR}/assets/voices/peer_connected.wav" ]]; then
  /usr/bin/python3 "${PROJECT_DIR}/tools/generate_assets.py" --child-name "$CHILD_NAME"
fi

echo "[4/6] Optimiere WLAN-Latenz & richte Direkt-Funk für unterwegs ein..."
# Wichtig beim Raspberry Pi Zero 2 W: WLAN-Power-Save abschalten verhindert 150ms Audio-Aussetzer!
sudo mkdir -p /etc/NetworkManager/conf.d
sudo tee /etc/NetworkManager/conf.d/90-funkspiel-wifi-lowlatency.conf >/dev/null <<'EOF'
[connection]
wifi.powersave = 2
EOF

if [[ "$TOPOLOGY" == "portable" && "$WIFI_MODE" != "skip" ]] && command -v nmcli >/dev/null 2>&1; then
  WIFI_IF="$(nmcli -t -f DEVICE,TYPE device status 2>/dev/null | awk -F: '$2=="wifi"{print $1; exit}')"
  if [[ -z "$WIFI_IF" ]]; then
    echo "  [Hinweis] Kein WLAN-Chip/USB-WLAN-Stick erkannt (z. B. älterer Pi 1/2 Model B ohne WLAN)."
    echo "            Im Heimnetz funktioniert die Verbindung trotzdem sofort per LAN-Kabel (eth0)!"
    echo "            Für tragbaren Betrieb am alten Model B einfach einen USB-WLAN-Stick einstecken & Skript erneut starten."
  else
    # Vorhandene Heim-WLANs auf Priorität 50 setzen, damit sie im 'auto'-Modus zu Hause Vorrang haben
    while IFS=: read -r cname ctype; do
      if [[ "$ctype" == "802-11-wireless" && "$cname" != "jabra-direkt-ap" && "$cname" != "jabra-direkt-client" ]]; then
        sudo nmcli connection modify "$cname" connection.autoconnect-priority 50 802-11-wireless.powersave 2 || true
      fi
    done < <(nmcli -t -f NAME,TYPE connection show 2>/dev/null || true)

    sudo nmcli connection delete "jabra-direkt-ap" >/dev/null 2>&1 || true
    sudo nmcli connection delete "jabra-direkt-client" >/dev/null 2>&1 || true

    if [[ "$ROLE" == "papa" ]]; then
      # Einheit 1 (Papa) spannt das Direkt-Funknetz (10.42.0.1) auf, sobald kein Heim-WLAN da ist (oder immer bei 'direct')
      AP_PRIO="-10"
      [[ "$WIFI_MODE" == "direct" ]] && AP_PRIO="100"
      sudo nmcli connection add type wifi ifname "$WIFI_IF" con-name "jabra-direkt-ap" autoconnect yes ssid "$WIFI_SSID" \
        802-11-wireless.mode ap \
        802-11-wireless.band bg \
        802-11-wireless.channel 6 \
        802-11-wireless.powersave 2 \
        ipv4.method shared \
        ipv4.addresses 10.42.0.1/24 \
        wifi-sec.key-mgmt wpa-psk \
        wifi-sec.psk "$WIFI_PASS" \
        connection.autoconnect-priority "$AP_PRIO" || echo "  [Hinweis] AP-Modus wird von diesem WLAN-Adapter ggf. nicht unterstützt (Heim-WLAN/Hotspot klappt trotzdem!)."
      [[ "$WIFI_MODE" == "direct" ]] && (sudo nmcli connection up "jabra-direkt-ap" || true)
    else
      # Einheit 2 (Kind) verbindet sich unterwegs automatisch mit Papas Direkt-Funknetz
      CL_PRIO="40"
      [[ "$WIFI_MODE" == "direct" ]] && CL_PRIO="100"
      sudo nmcli connection add type wifi ifname "$WIFI_IF" con-name "jabra-direkt-client" autoconnect yes ssid "$WIFI_SSID" \
        802-11-wireless.powersave 2 \
        wifi-sec.key-mgmt wpa-psk \
        wifi-sec.psk "$WIFI_PASS" \
        connection.autoconnect-priority "$CL_PRIO"
      [[ "$WIFI_MODE" == "direct" ]] && (sudo nmcli connection up "jabra-direkt-client" || true)
    fi
  fi
fi

echo "[5/6] Richte automatischen Systemstart (systemd) ein..."
SERVICE_FILE="/etc/systemd/system/jabra-funkspiel.service"
sudo tee "$SERVICE_FILE" >/dev/null <<EOF
[Unit]
Description=Jabra Funkspiel (${TOPOLOGY} - ${ROLE})
After=sound.target network.target NetworkManager.service

[Service]
Type=simple
User=${RUN_USER}
SupplementaryGroups=audio input plugdev
WorkingDirectory=${PROJECT_DIR}
Environment=PYTHONUNBUFFERED=1
ExecStart=/usr/bin/python3 -m funkspiel.main --config ${PROJECT_DIR}/config.json
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now jabra-funkspiel.service

echo "[6/6] Fertig eingerichtet!"
echo ""
if [[ "$TOPOLOGY" == "portable" ]]; then
  echo "Diese Einheit ist jetzt als '${ROLE}' konfiguriert:"
  echo "  - Zu Hause bucht sie sich ins Heim-WLAN ein & findet die andere Einheit automatisch."
  echo "  - Draußen / ohne Router verbinden sich Papa & Kind direkt über '${WIFI_SSID}'!"
fi
