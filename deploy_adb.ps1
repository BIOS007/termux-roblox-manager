param(
    [Parameter(Mandatory = $true)]
    [string]$Target
)

$ErrorActionPreference = "Stop"
$Dir = Split-Path -Parent $MyInvocation.MyCommand.Path

Write-Host "[1/4] Connecting to $Target..."
adb connect $Target

Write-Host "[2/4] Pushing files to /sdcard/Download/roblox-manager & /sdcard/RobloxManager..."
adb -s $Target shell "mkdir -p /sdcard/Download/roblox-manager /sdcard/RobloxManager"
adb -s $Target push "$Dir\manager.py" /sdcard/Download/roblox-manager/manager.py
adb -s $Target push "$Dir\setup.sh" /sdcard/Download/roblox-manager/setup.sh
adb -s $Target push "$Dir\config.json" /sdcard/RobloxManager/config.json

Write-Host "[3/4] Installing into Termux home (requires Root)..."
adb -s $Target shell "su 0 sh -c 'UID=\$(stat -c %u /data/data/com.termux/files/home); GID=\$(stat -c %g /data/data/com.termux/files/home); mkdir -p /data/data/com.termux/files/home/roblox-manager && cp /sdcard/Download/roblox-manager/* /data/data/com.termux/files/home/roblox-manager/ && sed -i \"s/\r$//\" /data/data/com.termux/files/home/roblox-manager/setup.sh /data/data/com.termux/files/home/roblox-manager/manager.py && chown -R \$UID:\$GID /data/data/com.termux/files/home/roblox-manager && chmod 755 /data/data/com.termux/files/home/roblox-manager/setup.sh /data/data/com.termux/files/home/roblox-manager/manager.py'"

Write-Host "[4/4] Done! Open Termux on the Cloud Phone and run:"
Write-Host "  cd ~/roblox-manager && ./setup.sh"
Write-Host "  rbx gui"
