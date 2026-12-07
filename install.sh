#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail

# Change REPO_RAW to your GitHub raw URL (e.g. https://raw.githubusercontent.com/yourname/termux-roblox-manager/main)
REPO_RAW="${REPO_RAW:-https://raw.githubusercontent.com/YOUR_USERNAME/termux-roblox-manager/main}"
INSTALL_DIR="$HOME/roblox-manager"
SHARED_CFG_DIR="/sdcard/RobloxManager"

echo "=========================================="
echo " Termux Roblox MultiHub One-Line Installer"
echo "=========================================="

if ! command -v curl >/dev/null 2>&1; then
    pkg update -y && pkg install -y curl
fi

mkdir -p "$INSTALL_DIR" "$SHARED_CFG_DIR"

echo "[1/3] Downloading files from $REPO_RAW..."
curl -fsSL "$REPO_RAW/manager.py" -o "$INSTALL_DIR/manager.py"
curl -fsSL "$REPO_RAW/setup.sh" -o "$INSTALL_DIR/setup.sh"

if [ ! -f "$SHARED_CFG_DIR/config.json" ]; then
    curl -fsSL "$REPO_RAW/config.json" -o "$SHARED_CFG_DIR/config.json"
    cp "$SHARED_CFG_DIR/config.json" "$INSTALL_DIR/config.json"
    echo "[OK] Created default config at $SHARED_CFG_DIR/config.json"
else
    echo "[OK] Keeping existing config at $SHARED_CFG_DIR/config.json"
fi

chmod +x "$INSTALL_DIR/setup.sh" "$INSTALL_DIR/manager.py"

echo "[2/3] Running setup.sh..."
cd "$INSTALL_DIR"
./setup.sh

echo "[3/3] Installation complete! Run 'rbx gui' or 'rbx start'."
