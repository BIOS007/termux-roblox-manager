# Termux Roblox Multi-Instance Auto-Rejoin & Floating Window Manager

Production-ready Python watchdog and Android Freeform window manager designed to run inside **Termux on a rooted Android device or rooted MuMu Player**.

## Files
- `config.json` — Place ID, VIP link code, intervals, window layout (`grid` or `cascade`), and account credentials.
- `manager.py` — Multi-command CLI (`rbx`), Roblox cookie/ticket/presence client, SQLite state tracker (`state.db`), and Freeform window tiler.
- `setup.sh` — One-click Termux installer (installs Python, `requests`, root `tsu`, Freeform settings, wake-lock, and the global `rbx` command).

## 1. Easy Installation (MuMu Player / Rooted Android)

1. **Enable Root in MuMu Player** (Settings -> Other -> Root Access ON) and install **Termux**.
2. **Push files via ADB** (optional, from PC):
   ```powershell
   adb connect 127.0.0.1:7555
   adb push config.json manager.py setup.sh /sdcard/Download/roblox-manager/
   ```
3. **Run one-click setup inside Termux**:
   ```bash
   mkdir -p ~/roblox-manager
   cp /sdcard/Download/roblox-manager/* ~/roblox-manager/
   cd ~/roblox-manager
   chmod +x setup.sh
   ./setup.sh
   ```

After `setup.sh` finishes, the `rbx` command is available **everywhere** in Termux!

## 2. Available Commands (`rbx`)

| Command | Description |
| --- | --- |
| `rbx start` (or `rbx`) | Start the auto-rejoin & floating window watchdog loop |
| `rbx status` | Check cookie validity, live Presence (In-Game/Offline), and rejoin counts |
| `rbx doctor` | Verify Python, `su` root access, screen size, and installed Roblox APKs |
| `rbx tile [grid\|cascade]` | Immediately re-tile all open Roblox floating windows |
| `rbx launch [target\|all]` | Force-stop and launch one account (by label/package) or `all` |
| `rbx stop [target\|all]` | Force-stop one account or `all` |
| `rbx ticket <target>` | Generate a fresh `rbx-authentication-ticket` for an account |
| `rbx logs [limit]` | Show recent auth & rejoin events from `state.db` |
| `rbx config [--edit]` | View current config summary or open `config.json` in editor |

Add `--dry-run` to preview `su -c` commands without executing Android actions, or `-c /path/to/config.json` to use a custom config file.
