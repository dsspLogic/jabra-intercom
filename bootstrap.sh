#!/usr/bin/env bash
# Vollautomatischer Ein-Zeilen-Installer für einen komplett frischen Raspberry Pi (OS Lite / Desktop)
# Beispiel (1-Box Sofort-Test mit beiden Headsets am Pi 3B):
#   curl -fsSL https://raw.githubusercontent.com/dsspLogic/jabra-intercom/main/bootstrap.sh | bash -s -- --dual-usb
# Beispiel (Tragbare Einheit 1 - Papa):
#   curl -fsSL https://raw.githubusercontent.com/dsspLogic/jabra-intercom/main/bootstrap.sh | bash -s -- --role papa
# Beispiel (Tragbare Einheit 2 - Kind mit Gehörschutz):
#   curl -fsSL https://raw.githubusercontent.com/dsspLogic/jabra-intercom/main/bootstrap.sh | bash -s -- --role kind
set -euo pipefail

INSTALL_DIR="${HOME}/jabra-intercom"
REPO_URL="https://github.com/dsspLogic/jabra-intercom.git"
TARBALL_URL="https://github.com/dsspLogic/jabra-intercom/archive/refs/heads/main.tar.gz"

echo "============================================================"
echo " Jabra Intercom – Vollautomatischer Download & Setup"
echo "============================================================"

if ! command -v git >/dev/null 2>&1; then
  echo "[0/6] Installiere git..."
  sudo apt-get update -qq
  sudo apt-get install -y -qq git curl
fi

if [[ -d "${INSTALL_DIR}/.git" ]]; then
  echo "[Download] Aktualisiere vorhandenes Verzeichnis ${INSTALL_DIR}..."
  git -C "$INSTALL_DIR" pull --ff-only
elif command -v git >/dev/null 2>&1; then
  rm -rf "$INSTALL_DIR"
  echo "[Download] Klone ${REPO_URL} nach ${INSTALL_DIR}..."
  git clone --depth=1 "$REPO_URL" "$INSTALL_DIR"
else
  rm -rf "$INSTALL_DIR"
  mkdir -p "$INSTALL_DIR"
  curl -fsSL "$TARBALL_URL" | tar -xz --strip-components=1 -C "$INSTALL_DIR"
fi

chmod +x "${INSTALL_DIR}/install_pi.sh" "${INSTALL_DIR}/tools/diagnose_jabra.py" "${INSTALL_DIR}/tools/generate_assets.py"

# Falls keine Argumente übergeben wurden:
# Wenn 2 USB-Headsets gleichzeitig am Pi stecken -> automatisch --dual-usb, sonst --role papa!
if [[ $# -eq 0 ]]; then
  USB_AUDIO_COUNT="$(ls -d /sys/class/sound/card*/device 2>/dev/null | xargs -I{} readlink -f {} 2>/dev/null | grep -c '/usb' || true)"
  if [[ "${USB_AUDIO_COUNT:-0}" -ge 2 ]]; then
    echo "[Auto-Erkennung] 2 USB-Headsets erkannt -> starte 1-Box-Modus (--dual-usb)!"
    exec bash "${INSTALL_DIR}/install_pi.sh" --dual-usb
  else
    echo "[Auto-Erkennung] Richtet Einheit 1 (--role papa) ein..."
    exec bash "${INSTALL_DIR}/install_pi.sh" --role papa
  fi
else
  exec bash "${INSTALL_DIR}/install_pi.sh" "$@"
fi
