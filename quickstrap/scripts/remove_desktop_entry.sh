#!/bin/bash
# Uninstall: remove the menu entry created by setup_desktop_entry.sh.
# The scan settings in ~/.config/czur-scan/ are kept on purpose.
set -eu

DESKTOP_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
DESKTOP_FILE="$DESKTOP_DIR/czur-scan.desktop"

if [ -f "$DESKTOP_FILE" ]; then
    rm -f "$DESKTOP_FILE"
    if command -v update-desktop-database >/dev/null 2>&1; then
        update-desktop-database "$DESKTOP_DIR" >/dev/null 2>&1 || true
    fi
    echo "Desktop entry removed: $DESKTOP_FILE"
else
    echo "No desktop entry found (nothing to remove)"
fi
echo "Settings are kept in ~/.config/czur-scan/ - delete that folder to reset them."
