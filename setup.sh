#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${PREFIX:-/data/data/com.termux/files/usr}/bin"

echo "=========================================="
echo " Termux Roblox Multi-Instance Setup"
echo "=========================================="

echo "[1/5] Updating Termux packages & installing Python..."
pkg update -y
pkg install -y python tsu

echo "[2/5] Installing Python dependencies..."
pip install requests || true

echo "[3/5] Installing global 'rbx' command..."
chmod +x "$SCRIPT_DIR/manager.py"
mkdir -p "$BIN_DIR"
cat > "$BIN_DIR/rbx" <<EOF
#!/data/data/com.termux/files/usr/bin/bash
exec python "$SCRIPT_DIR/manager.py" "\$@"
EOF
chmod +x "$BIN_DIR/rbx"
echo "[OK] Installed command: $BIN_DIR/rbx"

echo "[4/5] Acquiring Termux Wake-Lock..."
if command -v termux-wake-lock >/dev/null 2>&1; then
    termux-wake-lock || true
    echo "[OK] termux-wake-lock enabled."
else
    echo "[WARN] termux-wake-lock not found. Enable wake-lock from Termux notification."
fi

echo "[5/5] Enabling Android Freeform Window support (requires Root)..."
if command -v su >/dev/null 2>&1; then
    su -c "settings put global enable_freeform_support 1"
    su -c "settings put global force_resizable_activities 1"
    su -c "settings put global development_settings_enabled 1" || true
    echo "[OK] Freeform window settings applied."
else
    echo "[ERR] 'su' binary not found. Please root the device / enable Root in MuMu Player settings."
    exit 1
fi

echo ""
echo "[DONE] Setup complete! You can now run 'rbx' from anywhere:"
echo "  rbx doctor          # Check root, resolution & installed Roblox APKs"
echo "  rbx config --edit   # Edit Place ID, cookies & packages"
echo "  rbx status          # Check cookie validity & live presence"
echo "  rbx start           # Start auto-rejoin & floating window manager"
echo "  rbx --help          # See all available commands"
