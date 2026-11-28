#!/usr/bin/env bash
# Build del Counselor Companion in eseguibile onefile (macOS/Linux).
# Usa un venv isolato (non sporca il Python di sistema). Bundla certifi (fix cert macOS).
set -euo pipefail
cd "$(dirname "$0")"
python3 -m venv .build-venv
# shellcheck disable=SC1091
. .build-venv/bin/activate
DEPS="pyinstaller certifi pystray pillow"
# Su macOS serve anche pyobjc (backend pystray AppKit): senza, il binario parte
# headless e manca l'icona nella tray (bug self-update 1.1.25).
if [[ "$(uname -s)" == "Darwin" ]]; then
  DEPS="$DEPS pyobjc"
fi
pip install --quiet --upgrade pip $DEPS
pyinstaller --onefile --name counselor-companion --collect-data certifi --collect-all pystray --clean --noconfirm counselor_companion.py
if [[ "$(uname -s)" == "Darwin" ]]; then
  # Firma ad-hoc il binario nudo: il self-update lo copia dentro il .app e una
  # firma mancante fa uccidere il processo da macOS ("different Team IDs").
  codesign --force --sign - dist/counselor-companion
fi
deactivate
echo "OK → $(pwd)/dist/counselor-companion"
echo "Esegui:  ./dist/counselor-companion            (watch)"
echo "         ./dist/counselor-companion --once      (singolo ciclo)"
