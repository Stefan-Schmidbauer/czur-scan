#!/bin/bash
# Post-install: add CZUR Scan to the application menu.
set -eu

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DESKTOP_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
DESKTOP_FILE="$DESKTOP_DIR/czur-scan.desktop"

mkdir -p "$DESKTOP_DIR"
cat > "$DESKTOP_FILE" <<DESKTOP
[Desktop Entry]
Type=Application
Version=1.0
Name=CZUR Scan
GenericName=Document Scanner
Comment=Scan documents with a CZUR document camera
Exec="$PROJECT_ROOT/start.sh"
Icon=$PROJECT_ROOT/assets/icons/czur-scan.svg
Terminal=false
Categories=Graphics;Scanning;Office;
Keywords=scan;scanner;camera;document;pdf;czur;
StartupWMClass=Czur-scan
DESKTOP

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$DESKTOP_DIR" >/dev/null 2>&1 || true
fi
echo "Desktop entry created: $DESKTOP_FILE"
