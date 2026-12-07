#!/usr/bin/env python3
"""
Termux Roblox Multi-Instance Auto-Rejoin & Floating Window Manager.

Runs inside Termux on a rooted Android device (or rooted MuMu Player) to:
1. Validate .ROBLOSECURITY cookies and generate auth tickets.
2. Monitor Roblox Presence API for disconnects (Error 277, offline, wrong place).
3. Force-stop and relaunch instances into a target Place ID / VIP server in Freeform mode.
4. Automatically tile active Roblox floating windows in 'grid' or 'cascade' layout.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from dataclasses import dataclass
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import requests

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

ANSI_COLORS = {
    "INFO": "\033[96m",   # Cyan
    "OK": "\033[92m",     # Green
    "WARN": "\033[93m",   # Yellow
    "ERR": "\033[91m",    # Red
    "RESET": "\033[0m",
}


def log(level: str, message: str) -> None:
    """Print a color-coded timestamped log line."""
    now = datetime.now().strftime("%H:%M:%S")
    color = ANSI_COLORS.get(level, "")
    reset = ANSI_COLORS["RESET"] if color else ""
    tag = f"{level:<4}"
    print(f"[{now}] {color}[{tag}]{reset} {message}", flush=True)


# ---------------------------------------------------------------------------
# Data Models & Config
# ---------------------------------------------------------------------------

@dataclass
class DiscordConfig:
    webhook_url: str = ""
    notify_on_start: bool = True
    notify_on_rejoin: bool = True
    status_interval_min: float = 0.0


@dataclass
class Account:
    label: str
    package: str
    cookie: str
    enabled: bool = True
    place_id: int | None = None
    user_id: int | None = None
    username: str | None = None
    valid: bool = False


@dataclass
class Config:
    place_id: int
    vip_link_code: str
    check_interval_sec: float
    launch_delay_sec: float
    launch_grace_sec: float
    relog_interval_min: float
    auto_login: bool
    force_landscape: bool
    window_layout: str
    discord: DiscordConfig
    accounts: list[Account]


def load_config(config_path: Path) -> Config:
    """Load and validate configuration from JSON."""
    if not config_path.exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")

    with config_path.open("r", encoding="utf-8") as f:
        raw: dict[str, Any] = json.load(f)

    place_id = int(raw["place_id"])
    if place_id <= 0:
        raise ValueError("place_id must be a positive integer.")

    vip_link_code = str(raw.get("vip_link_code") or "").strip()
    check_interval_sec = max(5.0, float(raw.get("check_interval_sec", 60)))
    launch_delay_sec = max(0.0, float(raw.get("launch_delay_sec", 15)))
    launch_grace_sec = max(0.0, float(raw.get("launch_grace_sec", 90)))
    relog_interval_min = max(0.0, float(raw.get("relog_interval_min", 0)))
    auto_login = bool(raw.get("auto_login", True))
    force_landscape = bool(raw.get("force_landscape", True))
    window_layout = str(raw.get("window_layout", "cascade")).strip().lower()
    if window_layout not in ("grid", "cascade"):
        raise ValueError("window_layout must be 'grid' or 'cascade'.")

    raw_discord = raw.get("discord") or {}
    discord = DiscordConfig(
        webhook_url=str(raw_discord.get("webhook_url") or "").strip(),
        notify_on_start=bool(raw_discord.get("notify_on_start", True)),
        notify_on_rejoin=bool(raw_discord.get("notify_on_rejoin", True)),
        status_interval_min=max(0.0, float(raw_discord.get("status_interval_min", 0))),
    )

    raw_accounts = raw.get("accounts", [])
    if not isinstance(raw_accounts, list) or not raw_accounts:
        raise ValueError("accounts must be a non-empty list.")

    accounts: list[Account] = []
    for idx, item in enumerate(raw_accounts, start=1):
        label = str(item.get("label") or f"Acc-{idx}").strip()
        package = str(item.get("package") or "").strip()
        cookie = str(item.get("cookie") or "").strip()
        enabled = bool(item.get("enabled", True))
        raw_acc_place = item.get("place_id")
        acc_place_id = int(raw_acc_place) if raw_acc_place not in (None, "", 0) else None
        if not package:
            raise ValueError(f"Account '{label}' is missing 'package'.")
        if not cookie:
            raise ValueError(f"Account '{label}' is missing 'cookie'.")
        accounts.append(
            Account(
                label=label,
                package=package,
                cookie=cookie,
                enabled=enabled,
                place_id=acc_place_id,
            )
        )

    return Config(
        place_id=place_id,
        vip_link_code=vip_link_code,
        check_interval_sec=check_interval_sec,
        launch_delay_sec=launch_delay_sec,
        launch_grace_sec=launch_grace_sec,
        relog_interval_min=relog_interval_min,
        auto_login=auto_login,
        force_landscape=force_landscape,
        window_layout=window_layout,
        discord=discord,
        accounts=accounts,
    )


# ---------------------------------------------------------------------------
# SQLite State Persistence
# ---------------------------------------------------------------------------

class StateStore:
    """Lightweight SQLite store for account status and rejoin history."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path, timeout=10)

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS account_state (
                    package TEXT PRIMARY KEY,
                    label TEXT NOT NULL,
                    user_id INTEGER,
                    username TEXT,
                    last_presence_type INTEGER,
                    last_root_place_id INTEGER,
                    rejoin_count INTEGER NOT NULL DEFAULT 0,
                    last_rejoin_at TEXT,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    package TEXT NOT NULL,
                    label TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    details TEXT
                )
                """
            )

    def upsert_account(
        self,
        account: Account,
        presence_type: int | None = None,
        root_place_id: int | None = None,
        rejoined: bool = False,
    ) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT rejoin_count, last_rejoin_at FROM account_state WHERE package = ?",
                (account.package,),
            ).fetchone()
            rejoin_count = existing[0] if existing else 0
            last_rejoin_at = existing[1] if existing else None

            if rejoined:
                rejoin_count += 1
                last_rejoin_at = now

            conn.execute(
                """
                INSERT INTO account_state (
                    package, label, user_id, username,
                    last_presence_type, last_root_place_id,
                    rejoin_count, last_rejoin_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(package) DO UPDATE SET
                    label = excluded.label,
                    user_id = COALESCE(excluded.user_id, account_state.user_id),
                    username = COALESCE(excluded.username, account_state.username),
                    last_presence_type = COALESCE(excluded.last_presence_type, account_state.last_presence_type),
                    last_root_place_id = COALESCE(excluded.last_root_place_id, account_state.last_root_place_id),
                    rejoin_count = excluded.rejoin_count,
                    last_rejoin_at = excluded.last_rejoin_at,
                    updated_at = excluded.updated_at
                """,
                (
                    account.package,
                    account.label,
                    account.user_id,
                    account.username,
                    presence_type,
                    root_place_id,
                    rejoin_count,
                    last_rejoin_at,
                    now,
                ),
            )

    def log_event(self, account: Account, event_type: str, details: str = "") -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO events (timestamp, package, label, event_type, details)
                VALUES (?, ?, ?, ?, ?)
                """,
                (now, account.package, account.label, event_type, details),
            )

    def get_rejoin_counts(self) -> dict[str, tuple[int, str | None]]:
        """Return mapping of package -> (rejoin_count, last_rejoin_at)."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT package, rejoin_count, last_rejoin_at FROM account_state"
            ).fetchall()
        return {str(r[0]): (int(r[1]), r[2]) for r in rows}

    def get_recent_events(self, limit: int = 20) -> list[tuple[str, str, str, str, str]]:
        """Return recent events ordered newest first."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT timestamp, label, package, event_type, details
                FROM events
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [(str(r[0]), str(r[1]), str(r[2]), str(r[3]), str(r[4] or "")) for r in rows]


# ---------------------------------------------------------------------------
# Roblox API Client
# ---------------------------------------------------------------------------

class RobloxClient:
    """Handles Roblox authentication, CSRF tokens, auth tickets, and Presence API."""

    AUTH_USER_URL = "https://users.roblox.com/v1/users/authenticated"
    AUTH_TICKET_URL = "https://auth.roblox.com/v1/authentication-ticket"
    PRESENCE_URL = "https://presence.roblox.com/v1/presence/users"

    def __init__(self, timeout: float = 15.0) -> None:
        self.timeout = timeout
        self.last_rate_limited = False
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"
                ),
                "Accept": "application/json",
            }
        )

    @staticmethod
    def _cookie_header(cookie: str) -> dict[str, str]:
        return {"Cookie": f".ROBLOSECURITY={cookie}"}

    def validate_cookie(self, cookie: str) -> tuple[int, str] | None:
        """Validate .ROBLOSECURITY cookie and return (user_id, username) or None."""
        try:
            resp = self.session.get(
                self.AUTH_USER_URL,
                headers=self._cookie_header(cookie),
                timeout=self.timeout,
            )
            if resp.status_code == 200:
                data = resp.json()
                user_id = int(data["id"])
                username = str(data["name"])
                return user_id, username
            log("WARN", f"Cookie validation HTTP {resp.status_code}: {resp.text[:120]}")
            return None
        except (requests.RequestException, ValueError, KeyError) as exc:
            log("ERR", f"Cookie validation error: {exc}")
            return None

    def fetch_csrf_token(self, cookie: str) -> str | None:
        """Obtain an x-csrf-token from Roblox auth endpoint."""
        try:
            resp = self.session.post(
                self.AUTH_TICKET_URL,
                headers={
                    **self._cookie_header(cookie),
                    "Referer": "https://www.roblox.com/",
                    "Content-Type": "application/json",
                },
                timeout=self.timeout,
            )
            token = resp.headers.get("x-csrf-token")
            if token:
                return token
            log("WARN", f"No x-csrf-token returned (HTTP {resp.status_code}).")
            return None
        except requests.RequestException as exc:
            log("ERR", f"Failed to fetch x-csrf-token: {exc}")
            return None

    def get_authentication_ticket(self, cookie: str) -> str | None:
        """
        Fetch x-csrf-token and request an rbx-authentication-ticket
        for session handling / auto-login flows.
        """
        csrf_token = self.fetch_csrf_token(cookie)
        if not csrf_token:
            return None

        try:
            resp = self.session.post(
                self.AUTH_TICKET_URL,
                headers={
                    **self._cookie_header(cookie),
                    "x-csrf-token": csrf_token,
                    "Referer": "https://www.roblox.com/",
                    "Content-Type": "application/json",
                },
                timeout=self.timeout,
            )
            ticket = resp.headers.get("rbx-authentication-ticket")
            if resp.status_code == 200 and ticket:
                return ticket
            log("WARN", f"Auth ticket request failed (HTTP {resp.status_code}).")
            return None
        except requests.RequestException as exc:
            log("ERR", f"Auth ticket error: {exc}")
            return None

    def get_presences(self, user_ids: list[int], auth_cookie: str) -> dict[int, dict[str, Any]]:
        """Query Roblox Presence API for a list of user IDs."""
        if not user_ids:
            return {}

        self.last_rate_limited = False
        try:
            resp = self.session.post(
                self.PRESENCE_URL,
                json={"userIds": user_ids},
                headers={
                    **self._cookie_header(auth_cookie),
                    "Content-Type": "application/json",
                },
                timeout=self.timeout,
            )
            if resp.status_code == 429:
                self.last_rate_limited = True
                log("WARN", "Presence API rate-limited (HTTP 429); backing off 60s.")
                return {}
            if resp.status_code != 200:
                log("WARN", f"Presence API returned HTTP {resp.status_code}: {resp.text[:120]}")
                return {}

            payload = resp.json()
            presences: dict[int, dict[str, Any]] = {}
            for entry in payload.get("userPresences", []):
                uid = entry.get("userId")
                if uid is not None:
                    presences[int(uid)] = entry
            return presences
        except (requests.RequestException, ValueError, KeyError) as exc:
            log("ERR", f"Presence API request failed: {exc}")
            return {}


# ---------------------------------------------------------------------------
# Android Root & Freeform Window Controller
# ---------------------------------------------------------------------------

class AndroidController:
    """Executes root shell commands via `su -c` to manage Roblox apps & windows."""

    TASK_PATTERNS = (
        # Android 11-14: Task{abcd123 #45 type=standard A=10234:com.roblox.client ...}
        re.compile(r"Task\{[^}]*?#(?P<id>\d+)[^}]*?\b(?:A|affinity)=[^:\s}]*:?(?P<pkg>[^\s}]+)"),
        # Legacy TaskRecord{... #45 A=com.roblox.client ...}
        re.compile(r"TaskRecord\{[^}]*?#(?P<id>\d+)[^}]*?\b(?:A|affinity)=[^:\s}]*:?(?P<pkg>[^\s}]+)"),
        # Alternate format: taskId=45 ... realActivity=com.roblox.client/...
        re.compile(r"\btaskId=(?P<id>\d+)\b[^\n]*?(?:realActivity|mActivityComponent)=(?P<pkg>[a-zA-Z0-9_.]+)/"),
    )

    def __init__(self, dry_run: bool = False) -> None:
        self.dry_run = dry_run

    def run_root(self, command: str, timeout: int = 15) -> tuple[int, str, str]:
        """Execute a command as root via `su -c`."""
        if self.dry_run:
            log("INFO", f"[DRY-RUN] su -c \"{command}\"")
            return 0, "", ""

        try:
            proc = subprocess.run(
                ["su", "-c", command],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
        except FileNotFoundError:
            log("ERR", "'su' binary not found. Root access is required.")
            return 127, "", "su not found"
        except subprocess.TimeoutExpired:
            log("ERR", f"Root command timed out after {timeout}s: {command}")
            return 124, "", "timeout"
        except subprocess.SubprocessError as exc:
            log("ERR", f"Root command failed: {exc}")
            return 1, "", str(exc)

    def acquire_wake_lock(self) -> None:
        """Prevent Android from sleeping Termux CPU."""
        if self.dry_run:
            return
        try:
            subprocess.run(["termux-wake-lock"], capture_output=True, timeout=5)
            log("OK", "Termux wake-lock acquired.")
        except FileNotFoundError:
            log("WARN", "termux-wake-lock not available; keep screen/wake-lock enabled manually.")
        except subprocess.SubprocessError as exc:
            log("WARN", f"Could not acquire wake-lock: {exc}")

    def enable_freeform_support(self) -> None:
        """Enable Android Freeform multi-window settings via root."""
        cmds = [
            "settings put global enable_freeform_support 1",
            "settings put global force_resizable_activities 1",
        ]
        for cmd in cmds:
            rc, _, err = self.run_root(cmd)
            if rc != 0:
                log("WARN", f"Failed setting ({cmd}): {err}")
                return
        log("OK", "Android Freeform window support enabled.")

    def set_landscape(self) -> None:
        """Force Android screen orientation to Landscape before tiling windows."""
        self.run_root("settings put system accelerometer_rotation 0")
        rc, _, err = self.run_root("settings put system user_rotation 1")
        if rc != 0:
            log("WARN", f"Could not set landscape rotation: {err}")
            return
        time.sleep(0.8)
        log("OK", "Screen rotated to Landscape (user_rotation=1).")

    def get_screen_resolution(self) -> tuple[int, int]:
        """Detect screen width and height using `wm size` (accounting for landscape rotation)."""
        rc, out, err = self.run_root("wm size")
        if rc != 0 or not out:
            log("WARN", f"Could not read `wm size` ({err}); defaulting to 1920x1080.")
            return 1920, 1080

        match = re.search(r"Override size:\s*(\d+)x(\d+)", out) or re.search(r"Physical size:\s*(\d+)x(\d+)", out)
        if not match:
            log("WARN", f"Unexpected `wm size` output '{out}'; defaulting to 1920x1080.")
            return 1920, 1080

        w, h = int(match.group(1)), int(match.group(2))
        rc_rot, rot_out, _ = self.run_root("settings get system user_rotation")
        if rc_rot == 0 and rot_out.strip() in ("1", "3") and w < h:
            w, h = h, w
        return w, h

    def force_stop(self, package: str) -> bool:
        """Force-stop a specific Roblox package."""
        rc, _, err = self.run_root(f"am force-stop {package}")
        if rc != 0:
            log("ERR", f"am force-stop {package} failed: {err}")
            return False
        return True

    def is_running(self, package: str) -> bool:
        """Check if a Roblox package process is currently alive via `pidof`."""
        if self.dry_run:
            return True
        rc, out, _ = self.run_root(f"pidof {package}")
        return rc == 0 and bool(out.strip())

    def inject_cookie(self, package: str, cookie: str) -> bool:
        """
        Best-effort root injection of .ROBLOSECURITY into the app's WebView Cookies SQLite DB.
        Works when the app has been initialized at least once and uses unencrypted WebView cookies.
        """
        if self.dry_run:
            log("INFO", f"[DRY-RUN] Inject .ROBLOSECURITY into {package} WebView DB")
            return True

        candidates = [
            f"/data/data/{package}/app_webview/Default/Cookies",
            f"/data/data/{package}/app_webview/Cookies",
            f"/data/user/0/{package}/app_webview/Default/Cookies",
            f"/data/user/0/{package}/app_webview/Cookies",
        ]
        cookie_db = ""
        for cand in candidates:
            rc, _, _ = self.run_root(f"test -f {cand}")
            if rc == 0:
                cookie_db = cand
                break

        if not cookie_db:
            rc_find, find_out, _ = self.run_root(f"find /data/data/{package} -maxdepth 4 -name Cookies 2>/dev/null | head -n 1")
            if rc_find == 0 and find_out.strip():
                cookie_db = find_out.strip().splitlines()[0].strip()

        if not cookie_db:
            log("INFO", f"First run for {package}: initializing WebView Cookies DB...")
            self.grant_permissions(package)
            self.run_root(f"monkey -p {package} -c android.intent.category.LAUNCHER 1 >/dev/null 2>&1")
            for _ in range(8):
                time.sleep(1.5)
                for cand in candidates:
                    rc_chk, _, _ = self.run_root(f"test -f {cand}")
                    if rc_chk == 0:
                        cookie_db = cand
                        break
                if cookie_db:
                    break
            self.force_stop(package)
            time.sleep(1.0)
            if not cookie_db:
                log("WARN", f"WebView Cookies DB not found for {package}")
                return False

        tmp_dir = Path.home() / ".rbx_tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_db = str(tmp_dir / f"cookies_{package}.db")
        termux_uid = f"{os.getuid()}:{os.getgid()}"
        rc, _, err = self.run_root(
            f"rm -f {tmp_db} {tmp_db}-journal && cp {cookie_db} {tmp_db} && chown {termux_uid} {tmp_db} && chmod 600 {tmp_db}"
        )
        if rc != 0:
            log("WARN", f"Could not copy Cookies DB for {package}: {err}")
            return False

        try:
            with sqlite3.connect(tmp_db, timeout=5) as conn:
                existing = conn.execute(
                    "SELECT value FROM cookies WHERE host_key LIKE '%roblox.com' AND name = '.ROBLOSECURITY'"
                ).fetchone()
                if existing and existing[0] == cookie:
                    self.run_root(f"rm -f {tmp_db} {tmp_db}-journal")
                    return True

                cur = conn.execute(
                    "UPDATE cookies SET value = ?, encrypted_value = X'', is_secure = 1, is_httponly = 1 "
                    "WHERE host_key LIKE '%roblox.com' AND name = '.ROBLOSECURITY'",
                    (cookie,),
                )
                if cur.rowcount == 0:
                    now_webkit = int((time.time() + 11644473600) * 1_000_000)
                    exp_webkit = now_webkit + (365 * 86400 * 1_000_000)
                    known_vals: dict[str, Any] = {
                        "creation_utc": now_webkit,
                        "host_key": ".roblox.com",
                        "top_frame_site_key": "",
                        "name": ".ROBLOSECURITY",
                        "value": cookie,
                        "encrypted_value": b"",
                        "path": "/",
                        "expires_utc": exp_webkit,
                        "is_secure": 1,
                        "is_httponly": 1,
                        "last_access_utc": now_webkit,
                        "has_expires": 1,
                        "is_persistent": 1,
                        "priority": 1,
                        "samesite": -1,
                        "source_scheme": 2,
                        "source_port": 443,
                        "is_same_party": 0,
                        "has_cross_site_ancestor": 0,
                        "last_update_utc": now_webkit,
                    }
                    cols_info = conn.execute("PRAGMA table_info(cookies)").fetchall()
                    insert_cols: list[str] = []
                    insert_vals: list[Any] = []
                    for _, col_name, col_type, notnull, dflt_val, _ in cols_info:
                        if col_name in known_vals:
                            insert_cols.append(col_name)
                            insert_vals.append(known_vals[col_name])
                        elif notnull and dflt_val is None:
                            ctype = (col_type or "").upper()
                            insert_cols.append(col_name)
                            if "BLOB" in ctype:
                                insert_vals.append(b"")
                            elif "TEXT" in ctype or "CHAR" in ctype:
                                insert_vals.append("")
                            else:
                                insert_vals.append(0)
                    placeholders = ", ".join("?" for _ in insert_cols)
                    col_list = ", ".join(insert_cols)
                    conn.execute(f"INSERT INTO cookies ({col_list}) VALUES ({placeholders})", insert_vals)
            # Detect numeric UID:GID reliably via `ls -nd` (works on all Android shells)
            rc_ls, ls_out, _ = self.run_root(f"ls -nd /data/data/{package}")
            uid_gid = ""
            if rc_ls == 0 and ls_out:
                parts = ls_out.split()
                if len(parts) >= 4 and parts[2].isdigit() and parts[3].isdigit():
                    uid_gid = f"{parts[2]}:{parts[3]}"

            chown_cmd = f"chown {uid_gid} {cookie_db} && " if uid_gid else ""
            rc, _, err = self.run_root(
                f"rm -f {cookie_db}-journal {cookie_db}-wal {cookie_db}-shm && "
                f"cp {tmp_db} {cookie_db} && "
                f"{chown_cmd}"
                f"chmod 600 {cookie_db} && "
                f"rm -f {tmp_db}"
            )
            if rc != 0:
                log("WARN", f"Failed writing Cookies DB for {package} (rc={rc}): {err}")
                return False
            self.run_root(f"restorecon {cookie_db} 2>/dev/null || true")
            return True
        except sqlite3.Error as exc:
            log("WARN", f"SQLite cookie inject error for {package}: {exc}")
            self.run_root(f"rm -f {tmp_db}")
            return False

    def grant_permissions(self, package: str) -> None:
        """Silently grant storage, overlay, and notification permissions via root so popups don't appear."""
        cmd = (
            f"pm grant {package} android.permission.READ_EXTERNAL_STORAGE 2>/dev/null || true; "
            f"pm grant {package} android.permission.WRITE_EXTERNAL_STORAGE 2>/dev/null || true; "
            f"pm grant {package} android.permission.POST_NOTIFICATIONS 2>/dev/null || true; "
            f"appops set {package} MANAGE_EXTERNAL_STORAGE allow 2>/dev/null || true; "
            f"appops set {package} SYSTEM_ALERT_WINDOW allow 2>/dev/null || true"
        )
        self.run_root(cmd)

    def _get_package_uid(self, package: str) -> str | None:
        rc, out, _ = self.run_root(f"pm list packages -U {package}")
        if rc == 0 and out:
            m = re.search(rf"package:{re.escape(package)}\s+uid:(\d+)", out)
            if m:
                return m.group(1)
        rc2, out2, _ = self.run_root(f"dumpsys package {package} | grep -m1 userId=")
        if rc2 == 0 and out2:
            m2 = re.search(r"userId=(\d+)", out2)
            if m2:
                return m2.group(1)
        return None

    def optimize_device(self, extra_packages: list[str] | None = None) -> None:
        """
        Optimize Android for 24/7 multi-instance farming:
        1. Unrestricted data for GMS, Termux, and all Roblox/Noka/Delta packages.
        2. Clear & disable Google Play Store and Google Play Services.
        3. Battery 'Not optimized' (deviceidle whitelist + RUN_IN_BACKGROUND) for Termux and all Roblox/Noka/Delta packages.
        """
        detected = set(self.list_roblox_packages())
        if extra_packages:
            detected.update(extra_packages)

        unrestricted_pkgs = sorted(detected | {"com.termux", "com.google.android.gms"})
        for pkg in unrestricted_pkgs:
            uid = self._get_package_uid(pkg)
            if uid:
                self.run_root(f"cmd netpolicy add restrict-background-whitelist {uid} 2>/dev/null || true")

        # Battery: Not optimized for Termux + all Roblox/Noka/Delta clones
        battery_pkgs = sorted(detected | {"com.termux"})
        for pkg in battery_pkgs:
            self.run_root(
                f"dumpsys deviceidle whitelist +{pkg} 2>/dev/null || true; "
                f"cmd appops set {pkg} RUN_IN_BACKGROUND allow 2>/dev/null || true; "
                f"cmd appops set {pkg} RUN_ANY_IN_BACKGROUND allow 2>/dev/null || true"
            )

        # Clear data & disable Play Store ONLY; keep Google Play Services enabled (only clear data)
        self.run_root(
            "pm clear com.android.vending 2>/dev/null || true; "
            "pm disable-user --user 0 com.android.vending 2>/dev/null || true; "
            "pm enable com.google.android.gms 2>/dev/null || true; "
            "pm clear com.google.android.gms 2>/dev/null || true"
        )

        # Display & Developer optimizations (matching Noka setup video):
        # - Battery Manager off, Stay awake on, Animations off, Logger off, Dark theme on
        self.run_root(
            "settings put global development_settings_enabled 1; "
            "settings put global adaptive_battery_management_enabled 0; "
            "settings put global stay_on_while_plugged_in 7; "
            "settings put global window_animation_scale 0; "
            "settings put global transition_animation_scale 0; "
            "settings put global animator_duration_scale 0; "
            "settings put global enable_freeform_support 1; "
            "settings put global force_resizable_activities 1; "
            "setprop persist.logd.size off 2>/dev/null || true; "
            "cmd uimode night yes 2>/dev/null || settings put secure ui_night_mode 2"
        )

        # Set Smallest Width >= 750 dp via wm density
        w, h = self.get_screen_resolution()
        min_px = min(w, h)
        target_dpi = max(120, int(min_px * 160 / 750))
        self.run_root(f"wm density {target_dpi}")

        log("OK", f"Device optimized (750dp -> {target_dpi}dpi, animations off, dark mode, Play Store/GMS disabled, {len(battery_pkgs)} app(s) whitelisted).")

    @staticmethod
    def build_deep_link(place_id: int, vip_link_code: str = "") -> str:
        """Build an Android deep link supporting Place ID, privateServerLinkCode, and Share Server URLs."""
        code = vip_link_code.strip()
        if not code:
            return f"roblox://placeId={place_id}"

        # Case 1: Full Roblox Share link (e.g. https://www.roblox.com/share?code=xxx&type=Server)
        share_match = re.search(r"[?&]code=([a-zA-Z0-9_-]+)", code)
        if share_match or ("roblox.com/share" in code):
            share_code = share_match.group(1) if share_match else code
            return f"https://www.roblox.com/share?code={share_code}&type=Server"

        # Case 2: Full game URL with privateServerLinkCode=...
        priv_match = re.search(r"[?&]privateServerLinkCode=([a-zA-Z0-9_-]+)", code)
        if priv_match:
            return f"roblox://placeId={place_id}&linkCode={priv_match.group(1)}"

        # Case 3: Raw 32-char hex share code
        if re.fullmatch(r"[0-9a-fA-F]{32}", code):
            return f"https://www.roblox.com/share?code={code}&type=Server"

        # Case 4: Numeric / legacy linkCode
        return f"roblox://placeId={place_id}&linkCode={code}"

    def launch_game(
        self,
        package: str,
        place_id: int,
        vip_link_code: str = "",
        auth_ticket: str | None = None,  # kept for signature compatibility
    ) -> bool:
        """Launch Roblox package directly into Place ID (or VIP Share URL) in Freeform mode."""
        _ = auth_ticket
        deep_link = self.build_deep_link(place_id, vip_link_code)

        cmd = (
            f'am start -a android.intent.action.VIEW '
            f'-d "{deep_link}" -p {package} --windowingMode 5'
        )
        rc, _, err = self.run_root(cmd)
        if rc != 0:
            log("ERR", f"Failed to launch {package}: {err}")
            return False
        return True

    def list_roblox_packages(self) -> list[str]:
        """List installed Roblox and cloned packages (roblox, noka, delta) via `pm list packages`."""
        rc, out, err = self.run_root("pm list packages")
        if rc != 0 or not out:
            if err:
                log("WARN", f"pm list packages failed: {err}")
            return []
        pkgs = []
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("package:"):
                pkg = line.split("package:", 1)[1].strip()
                low = pkg.lower()
                if "roblox" in low or "noka" in low or "delta" in low:
                    pkgs.append(pkg)
        return sorted(pkgs)

    def get_package_task_ids(self, target_packages: set[str]) -> dict[str, int]:
        """Parse `dumpsys activity activities` to map each package to its active Task ID."""
        rc, out, err = self.run_root("dumpsys activity activities", timeout=20)
        if rc != 0 or not out:
            log("WARN", f"dumpsys activity activities failed: {err}")
            return {}

        task_map: dict[str, int] = {}
        current_task_id: int | None = None

        for line in out.splitlines():
            # Direct single-line match
            for pattern in self.TASK_PATTERNS:
                match = pattern.search(line)
                if match:
                    tid = int(match.group("id"))
                    pkg = match.group("pkg").split("/")[0].strip()
                    if pkg in target_packages and pkg not in task_map:
                        task_map[pkg] = tid
                    current_task_id = tid
                    break
            else:
                # Track Task header in case package appears on a subsequent line
                header = re.search(r"(?:Task|TaskRecord)\{[^}]*?#(\d+)", line)
                if header:
                    current_task_id = int(header.group(1))
                elif current_task_id is not None:
                    for pkg in target_packages:
                        if pkg not in task_map and (f" {pkg}/" in line or f":{pkg}" in line or f"={pkg}" in line):
                            task_map[pkg] = current_task_id

        return task_map

    def resize_task(self, task_id: int, left: int, top: int, right: int, bottom: int) -> bool:
        """Resize and move an Android task window."""
        cmd = f"cmd activity task resize {task_id} {left} {top} {right} {bottom}"
        rc, _, err = self.run_root(cmd)
        if rc != 0:
            log("WARN", f"Failed to resize task {task_id}: {err}")
            return False
        return True

    def tile_windows(self, packages: list[str], layout: str, force_landscape: bool = True) -> int:
        """Automatically arrange all active Roblox floating windows. Returns count of tiled windows."""
        if force_landscape:
            self.set_landscape()

        target_set = set(packages)
        task_map = self.get_package_task_ids(target_set)
        active = [(pkg, task_map[pkg]) for pkg in packages if pkg in task_map]

        if not active:
            log("WARN", "No active Roblox Task IDs found to tile.")
            return 0

        width, height = self.get_screen_resolution()
        margin_x = 12
        margin_top = 48
        margin_bottom = 48
        usable_w = max(400, width - 2 * margin_x)
        usable_h = max(300, height - margin_top - margin_bottom)

        count = len(active)
        if layout == "grid":
            cols = math.ceil(math.sqrt(count))
            rows = math.ceil(count / cols)
            gap = 8
            cell_w = (usable_w - gap * (cols - 1)) // cols
            cell_h = (usable_h - gap * (rows - 1)) // rows

            for idx, (pkg, tid) in enumerate(active):
                row = idx // cols
                col = idx % cols
                left = margin_x + col * (cell_w + gap)
                top = margin_top + row * (cell_h + gap)
                right = left + cell_w
                bottom = top + cell_h
                if self.resize_task(tid, left, top, right, bottom):
                    log("OK", f"Tiled [grid] {pkg} (Task {tid}) -> ({left}, {top}, {right}, {bottom})")
        else:
            # Cascade layout: compact stepped stack with visible title bars
            win_w = int(usable_w * 0.48)
            win_h = int(usable_h * 0.56)
            step_x = 32
            step_y = 36
            max_offset_x = max(1, usable_w - win_w)
            max_offset_y = max(1, usable_h - win_h)

            for idx, (pkg, tid) in enumerate(active):
                offset_x = (idx * step_x) % max_offset_x
                offset_y = (idx * step_y) % max_offset_y
                left = margin_x + offset_x
                top = margin_top + offset_y
                right = left + win_w
                bottom = top + win_h
                if self.resize_task(tid, left, top, right, bottom):
                    log("OK", f"Tiled [cascade] {pkg} (Task {tid}) -> ({left}, {top}, {right}, {bottom})")

        return len(active)

    def tile_after_launch(self, packages: list[str], layout: str, force_landscape: bool = True) -> None:
        """Wait for launched Roblox activities to register Task IDs, then tile (with 1 retry for slow starts)."""
        time.sleep(4.0)
        tiled = self.tile_windows(packages, layout, force_landscape=force_landscape)
        if tiled < len(packages) and not self.dry_run:
            time.sleep(4.0)
            self.tile_windows(packages, layout, force_landscape=False)


# ---------------------------------------------------------------------------
# Discord Webhook Notifier
# ---------------------------------------------------------------------------

class DiscordNotifier:
    """Sends non-blocking, fault-tolerant Discord webhook embeds."""

    def __init__(self, config: DiscordConfig) -> None:
        self.config = config

    @property
    def enabled(self) -> bool:
        return bool(self.config.webhook_url)

    def send_embed(self, title: str, description: str, color: int = 0x38BDF8, fields: list[dict[str, Any]] | None = None) -> bool:
        if not self.enabled:
            return False
        embed: dict[str, Any] = {
            "title": title,
            "description": description,
            "color": color,
            "timestamp": datetime.utcnow().isoformat(timespec="seconds") + "Z",
            "footer": {"text": "Termux Roblox MultiHub"},
        }
        if fields:
            embed["fields"] = fields
        try:
            resp = requests.post(
                self.config.webhook_url,
                json={"embeds": [embed]},
                timeout=10,
            )
            return resp.status_code in (200, 204)
        except requests.RequestException as exc:
            log("WARN", f"Discord webhook error: {exc}")
            return False

    def notify_start(self, accounts: list[Account], default_place_id: int) -> None:
        if not self.enabled or not self.config.notify_on_start:
            return
        lines = [f"• **{a.label}** (`{a.username}`) -> `{a.package}` (Place `{a.place_id or default_place_id}`)" for a in accounts]
        self.send_embed(
            "Watchdog Started",
            "\n".join(lines) or "No active accounts",
            color=0x22C55E,
        )

    def notify_rejoin(self, account: Account, target_place: int, reason: str) -> None:
        if not self.enabled or not self.config.notify_on_rejoin:
            return
        self.send_embed(
            f"Auto-Rejoin: {account.label}",
            f"Account **{account.username or account.label}** (`{account.package}`) is rejoining Place `{target_place}`.",
            color=0xF59E0B,
            fields=[{"name": "Reason", "value": reason, "inline": True}],
        )

    def notify_status(self, rows: list[tuple[Account, str, int | None, int]]) -> None:
        if not self.enabled:
            return
        lines = []
        for acc, status_text, place_id, rejoin_count in rows:
            lines.append(f"• **{acc.label}** (`{acc.username}`): {status_text} | Place `{place_id}` | Rejoins: `{rejoin_count}`")
        self.send_embed("MultiHub Status Report", "\n".join(lines) or "No accounts", color=0x38BDF8)


# ---------------------------------------------------------------------------
# Watchdog Orchestrator
# ---------------------------------------------------------------------------

PRESENCE_LABELS = {
    0: "Offline",
    1: "Website/Lobby",
    2: "In-Game",
    3: "In-Studio",
}


class WatchdogManager:
    """Main execution loop coordinating cookie auth, presence checks, auto-login, Discord & window tiling."""

    def __init__(self, config: Config, state: StateStore, dry_run: bool = False) -> None:
        self.config = config
        self.state = state
        self.roblox = RobloxClient()
        self.android = AndroidController(dry_run=dry_run)
        self.discord = DiscordNotifier(config.discord)
        self._running = True

    def stop(self) -> None:
        self._running = False

    def initialize(self) -> list[Account]:
        """Prepare environment and validate all enabled accounts."""
        self.android.acquire_wake_lock()
        self.android.enable_freeform_support()
        self.android.optimize_device([acc.package for acc in self.config.accounts])

        enabled_accounts = [acc for acc in self.config.accounts if acc.enabled]
        log("INFO", f"Validating {len(enabled_accounts)} enabled account cookie(s)...")
        valid_accounts: list[Account] = []
        for idx, acc in enumerate(enabled_accounts):
            if idx > 0:
                time.sleep(0.5)
            result = self.roblox.validate_cookie(acc.cookie)
            if result is not None:
                acc.user_id, acc.username = result
                acc.valid = True
                valid_accounts.append(acc)
                self.state.upsert_account(acc)
                self.state.log_event(acc, "AUTH_OK", f"user_id={acc.user_id}, username={acc.username}")
                log("OK", f"[{acc.label}] Authenticated as {acc.username} (ID: {acc.user_id}) -> {acc.package}")
            else:
                acc.valid = False
                self.state.log_event(acc, "AUTH_FAIL", "Invalid or expired .ROBLOSECURITY cookie")
                log("ERR", f"[{acc.label}] Invalid .ROBLOSECURITY cookie for {acc.package}; skipping.")

        return valid_accounts

    def _prepare_and_launch(self, acc: Account, target_place: int) -> bool:
        """Grant permissions, force-stop, inject cookie, and launch into target Place ID."""
        self.android.grant_permissions(acc.package)
        self.android.force_stop(acc.package)
        time.sleep(1.0)

        if self.config.auto_login:
            if not self.android.inject_cookie(acc.package, acc.cookie):
                log("ERR", f"[{acc.label}] Cookie injection failed for {acc.package}; skipping launch.")
                return False
            log("INFO", f"[{acc.label}] Injected .ROBLOSECURITY into {acc.package}.")

        return self.android.launch_game(
            acc.package,
            target_place,
            self.config.vip_link_code,
        )

    def run(self) -> None:
        """Start the infinite Presence + Process watchdog loop."""
        valid_accounts = self.initialize()
        if not valid_accounts:
            log("ERR", "No valid enabled accounts available. Check config.json.")
            sys.exit(1)

        self.discord.notify_start(valid_accounts, self.config.place_id)

        first_cycle = True
        pending_settle_tile = False
        auth_cookie = valid_accounts[0].cookie
        user_ids = [acc.user_id for acc in valid_accounts if acc.user_id is not None]
        last_launch_ts: dict[str, float] = {acc.package: 0.0 for acc in valid_accounts}
        fail_strikes: dict[str, int] = {acc.package: 0 for acc in valid_accounts}
        last_discord_status_ts = time.time()

        log(
            "INFO",
            f"Watchdog started | Default Place: {self.config.place_id} | "
            f"Interval: {self.config.check_interval_sec}s | Grace: {self.config.launch_grace_sec}s | "
            f"Layout: {self.config.window_layout} | Auto-Login: {self.config.auto_login} | "
            f"Discord: {'ON' if self.discord.enabled else 'OFF'}",
        )

        while self._running:
            presences = self.roblox.get_presences(user_ids, auth_cookie)
            relaunched_any = False
            status_rows: list[tuple[Account, str, int | None, int]] = []
            rejoins = self.state.get_rejoin_counts()

            for acc in valid_accounts:
                if not self._running:
                    break

                assert acc.user_id is not None
                target_place = acc.place_id or self.config.place_id
                pdata = presences.get(acc.user_id)
                p_type = int(pdata.get("userPresenceType") or 0) if pdata else None
                root_place = pdata.get("rootPlaceId") if pdata else None
                root_place_int = int(root_place) if root_place is not None else None
                p_label = PRESENCE_LABELS.get(p_type, f"Unknown({p_type})") if p_type is not None else "NoData"

                proc_alive = self.android.is_running(acc.package)
                r_count = rejoins.get(acc.package, (0, None))[0]
                since_launch = time.time() - last_launch_ts.get(acc.package, 0.0)
                in_grace = last_launch_ts.get(acc.package, 0.0) > 0 and since_launch < self.config.launch_grace_sec
                relog_due = (
                    self.config.relog_interval_min > 0
                    and last_launch_ts.get(acc.package, 0.0) > 0
                    and since_launch >= self.config.relog_interval_min * 60
                )

                if not proc_alive:
                    reason = "Process crashed/closed"
                elif relog_due:
                    reason = f"Scheduled relog ({self.config.relog_interval_min}m)"
                elif p_type == 2 and root_place_int == target_place:
                    fail_strikes[acc.package] = 0
                    log("OK", f"[{acc.label}] {acc.username} is In-Game (Place {root_place_int}).")
                    self.state.upsert_account(acc, presence_type=p_type, root_place_id=root_place_int)
                    status_rows.append((acc, "In-Game", root_place_int, r_count))
                    continue
                elif in_grace:
                    wait_left = int(self.config.launch_grace_sec - since_launch)
                    log("INFO", f"[{acc.label}] Loading game & running script ({wait_left}s grace left)...")
                    status_rows.append((acc, f"Loading ({wait_left}s grace)", target_place, r_count))
                    continue
                elif pdata is None:
                    # Presence API rate-limited (429) or unreachable; process is alive so don't false-rejoin
                    log("WARN", f"[{acc.label}] Presence API unavailable; process is alive, skipping rejoin.")
                    status_rows.append((acc, "Alive (Presence unavailable)", target_place, r_count))
                    continue
                else:
                    fail_strikes[acc.package] = fail_strikes.get(acc.package, 0) + 1
                    reason = f"Presence={p_label}" if p_type != 2 else f"Wrong Place ({root_place_int} != {target_place})"
                    if fail_strikes[acc.package] < 2:
                        log("WARN", f"[{acc.label}] {reason} (strike 1/2, waiting 1 more check before rejoin).")
                        status_rows.append((acc, f"Check 1/2 ({reason})", target_place, r_count))
                        continue

                log("WARN", f"[{acc.label}] {acc.username} needs rejoin ({reason}). Restarting {acc.package}...")
                if self._prepare_and_launch(acc, target_place):
                    relaunched_any = True
                    last_launch_ts[acc.package] = time.time()
                    fail_strikes[acc.package] = 0
                    self.state.upsert_account(
                        acc,
                        presence_type=p_type,
                        root_place_id=root_place_int,
                        rejoined=True,
                    )
                    self.state.log_event(acc, "REJOIN", reason)
                    self.discord.notify_rejoin(acc, target_place, reason)
                    status_rows.append((acc, f"Rejoining ({reason})", target_place, r_count + 1))
                    log("OK", f"[{acc.label}] Launched {acc.package} into Place {target_place}.")
                    if self.config.launch_delay_sec > 0:
                        time.sleep(self.config.launch_delay_sec)

            if relaunched_any or first_cycle:
                packages = [acc.package for acc in valid_accounts]
                if relaunched_any:
                    self.android.tile_after_launch(packages, self.config.window_layout, force_landscape=self.config.force_landscape)
                    pending_settle_tile = True
                else:
                    self.android.tile_windows(packages, self.config.window_layout, force_landscape=self.config.force_landscape)
                first_cycle = False
            elif pending_settle_tile:
                # Re-tile neatly once all launched windows finish warming up
                any_in_grace = any(
                    last_launch_ts.get(acc.package, 0.0) > 0
                    and (time.time() - last_launch_ts.get(acc.package, 0.0)) < self.config.launch_grace_sec
                    for acc in valid_accounts
                )
                if not any_in_grace:
                    self.android.tile_windows([acc.package for acc in valid_accounts], self.config.window_layout, force_landscape=self.config.force_landscape)
                    pending_settle_tile = False

            if (
                self.discord.enabled
                and self.config.discord.status_interval_min > 0
                and (time.time() - last_discord_status_ts) >= self.config.discord.status_interval_min * 60
            ):
                self.discord.notify_status(status_rows)
                last_discord_status_ts = time.time()

            # Interruptible sleep (with extra 60s backoff if Presence API returned 429)
            sleep_remaining = self.config.check_interval_sec + (60.0 if self.roblox.last_rate_limited else 0.0)
            while self._running and sleep_remaining > 0:
                step = min(1.0, sleep_remaining)
                time.sleep(step)
                sleep_remaining -= step

        log("INFO", "Watchdog stopped cleanly.")


# ---------------------------------------------------------------------------
# CLI Subcommands & Entrypoint
# ---------------------------------------------------------------------------

def _resolve_targets(accounts: list[Account], target: str) -> list[Account]:
    """Match accounts by 'all', label (case-insensitive), or package name."""
    if target.lower() == "all":
        return accounts
    matched = [
        acc for acc in accounts
        if acc.label.lower() == target.lower() or acc.package.lower() == target.lower()
    ]
    if not matched:
        raise ValueError(f"No account matching '{target}' found in config.json.")
    return matched


def cmd_start(args: argparse.Namespace) -> None:
    config = load_config(args.config)
    state = StateStore(args.config.resolve().parent / "state.db")
    manager = WatchdogManager(config=config, state=state, dry_run=args.dry_run)

    def _handle_signal(signum: int, _frame: Any) -> None:
        log("INFO", f"Received signal {signum}, shutting down...")
        manager.stop()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)
    manager.run()


def cmd_status(args: argparse.Namespace) -> None:
    config = load_config(args.config)
    state = StateStore(args.config.resolve().parent / "state.db")
    roblox = RobloxClient()
    rejoins = state.get_rejoin_counts()

    valid_accounts: list[Account] = []
    for acc in config.accounts:
        res = roblox.validate_cookie(acc.cookie)
        if res:
            acc.user_id, acc.username = res
            acc.valid = True
            valid_accounts.append(acc)

    presences: dict[int, dict[str, Any]] = {}
    if valid_accounts:
        uids = [a.user_id for a in valid_accounts if a.user_id is not None]
        presences = roblox.get_presences(uids, valid_accounts[0].cookie)

    log("INFO", f"Target Place ID: {config.place_id} | Layout: {config.window_layout}")
    for acc in config.accounts:
        r_count, r_at = rejoins.get(acc.package, (0, None))
        if not acc.valid or acc.user_id is None:
            log("ERR", f"[{acc.label}] {acc.package} | Cookie INVALID | Rejoins: {r_count}")
            continue
        pdata = presences.get(acc.user_id, {})
        p_type = pdata.get("userPresenceType")
        root_place = pdata.get("rootPlaceId")
        p_label = PRESENCE_LABELS.get(int(p_type), "Unknown") if p_type is not None else "NoData"
        level = "OK" if (p_type == 2 and root_place == config.place_id) else "WARN"
        last_str = f" (last: {r_at})" if r_at else ""
        log(
            level,
            f"[{acc.label}] {acc.username} ({acc.package}) | {p_label} | "
            f"Place: {root_place} | Rejoins: {r_count}{last_str}",
        )


def cmd_tile(args: argparse.Namespace) -> None:
    config = load_config(args.config)
    layout = args.layout or config.window_layout
    android = AndroidController(dry_run=args.dry_run)
    android.enable_freeform_support()
    android.tile_windows([acc.package for acc in config.accounts], layout, force_landscape=config.force_landscape)


def cmd_launch(args: argparse.Namespace) -> None:
    config = load_config(args.config)
    targets = _resolve_targets(config.accounts, args.target)
    android = AndroidController(dry_run=args.dry_run)
    roblox = RobloxClient()
    android.enable_freeform_support()

    for idx, acc in enumerate(targets):
        target_place = acc.place_id or config.place_id
        log("INFO", f"[{acc.label}] Launching {acc.package} -> Place {target_place}...")
        android.grant_permissions(acc.package)
        android.force_stop(acc.package)
        time.sleep(1.0)
        if config.auto_login and not android.inject_cookie(acc.package, acc.cookie):
            log("ERR", f"[{acc.label}] Cookie injection failed for {acc.package}; skipping launch.")
            continue
        if android.launch_game(acc.package, target_place, config.vip_link_code):
            log("OK", f"[{acc.label}] Launched {acc.package}.")
        if idx < len(targets) - 1 and config.launch_delay_sec > 0:
            time.sleep(config.launch_delay_sec)

    if not args.no_tile:
        android.tile_after_launch([acc.package for acc in config.accounts], config.window_layout, force_landscape=config.force_landscape)


def cmd_grant(args: argparse.Namespace) -> None:
    """Grant storage, overlay, and notification permissions to configured packages."""
    config = load_config(args.config)
    targets = _resolve_targets(config.accounts, args.target)
    android = AndroidController(dry_run=args.dry_run)
    for acc in targets:
        android.grant_permissions(acc.package)
        log("OK", f"[{acc.label}] Granted storage/overlay/notification permissions for {acc.package}.")


def cmd_optimize(args: argparse.Namespace) -> None:
    """Disable Play Store/GMS, set Not Optimized battery & Unrestricted Data for Termux + clones."""
    extra: list[str] = []
    if args.config.exists():
        try:
            extra = [acc.package for acc in load_config(args.config).accounts]
        except Exception:
            pass
    android = AndroidController(dry_run=args.dry_run)
    android.optimize_device(extra)


def cmd_login(args: argparse.Namespace) -> None:
    """Inject .ROBLOSECURITY cookie into app WebView DB and generate auth ticket."""
    config = load_config(args.config)
    targets = _resolve_targets(config.accounts, args.target)
    android = AndroidController(dry_run=args.dry_run)
    roblox = RobloxClient()

    for acc in targets:
        res = roblox.validate_cookie(acc.cookie)
        if not res:
            log("ERR", f"[{acc.label}] Invalid cookie; skipping login.")
            continue
        uid, uname = res
        android.force_stop(acc.package)
        injected = android.inject_cookie(acc.package, acc.cookie)
        ticket = roblox.get_authentication_ticket(acc.cookie)
        log("OK" if injected else "WARN", f"[{acc.label}] {uname} ({uid}) | WebView cookie inject: {injected} | Ticket: {'OK' if ticket else 'FAIL'}")


def cmd_stop(args: argparse.Namespace) -> None:
    config = load_config(args.config)
    targets = _resolve_targets(config.accounts, args.target)
    android = AndroidController(dry_run=args.dry_run)
    for acc in targets:
        if android.force_stop(acc.package):
            log("OK", f"[{acc.label}] Stopped {acc.package}.")


def cmd_ticket(args: argparse.Namespace) -> None:
    config = load_config(args.config)
    targets = _resolve_targets(config.accounts, args.target)
    roblox = RobloxClient()
    for acc in targets:
        ticket = roblox.get_authentication_ticket(acc.cookie)
        if ticket:
            log("OK", f"[{acc.label}] rbx-authentication-ticket: {ticket}")
        else:
            log("ERR", f"[{acc.label}] Failed to generate authentication ticket.")


def cmd_logs(args: argparse.Namespace) -> None:
    state = StateStore(args.config.resolve().parent / "state.db")
    events = state.get_recent_events(limit=args.limit)
    if not events:
        log("INFO", "No events recorded yet.")
        return
    for ts, label, pkg, ev_type, details in events:
        level = "ERR" if "FAIL" in ev_type else ("WARN" if ev_type == "REJOIN" else "OK")
        log(level, f"{ts} | [{label}] {pkg} | {ev_type} | {details}")


def cmd_config(args: argparse.Namespace) -> None:
    if args.edit:
        editor = os.environ.get("EDITOR") or shutil.which("nano") or shutil.which("vi")
        if not editor:
            log("ERR", "No text editor found ($EDITOR, nano, vi). Edit config.json manually.")
            sys.exit(1)
        subprocess.run([editor, str(args.config)])
        return

    config = load_config(args.config)
    log("INFO", f"Config Path    : {args.config}")
    log("INFO", f"Place ID       : {config.place_id}")
    log("INFO", f"VIP Link Code  : {config.vip_link_code or '(none)'}")
    log("INFO", f"Check Interval : {config.check_interval_sec}s")
    log("INFO", f"Launch Delay   : {config.launch_delay_sec}s")
    log("INFO", f"Window Layout  : {config.window_layout}")
    log("INFO", f"Accounts ({len(config.accounts)}):")
    for acc in config.accounts:
        log("INFO", f"  - {acc.label}: {acc.package}")


def _autoexec_dir(custom_dir: str = "") -> Path:
    return Path(custom_dir.strip() or "/sdcard/Delta/Autoexecute")


def list_autoexec_files(autoexec_dir: str = "") -> list[str]:
    target = _autoexec_dir(autoexec_dir)
    if not target.exists():
        return []
    return sorted(p.name for p in target.iterdir() if p.is_file())


def write_autoexec_script(filename: str, content: str, autoexec_dir: str = "") -> Path:
    safe_name = Path(filename.strip() or "autoexec.lua").name
    target_dir = _autoexec_dir(autoexec_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    target_file = target_dir / safe_name
    target_file.write_text(content, encoding="utf-8")
    return target_file


def delete_autoexec_script(filename: str, autoexec_dir: str = "") -> bool:
    safe_name = Path(filename.strip()).name
    if not safe_name:
        return False
    target_file = _autoexec_dir(autoexec_dir) / safe_name
    if target_file.exists() and target_file.is_file():
        target_file.unlink()
        return True
    return False


def cmd_autoexec(args: argparse.Namespace) -> None:
    target_dir = args.dir or "/sdcard/Delta/Autoexecute"
    if args.action == "list":
        files = list_autoexec_files(target_dir)
        if not files:
            log("WARN", f"No scripts found in {target_dir}")
            return
        log("OK", f"Delta Autoexecute scripts in {target_dir} ({len(files)}):")
        for f in files:
            log("INFO", f"  - {f}")
    elif args.action == "set":
        if not args.script_file:
            raise ValueError("--file is required with 'set'.")
        src = Path(args.script_file)
        if not src.exists():
            raise FileNotFoundError(f"Source script not found: {src}")
        dest = write_autoexec_script(args.name or src.name, src.read_text(encoding="utf-8"), target_dir)
        log("OK", f"Installed Delta Autoexecute script -> {dest}")
    elif args.action == "rm":
        if not args.name:
            raise ValueError("Filename is required with 'rm'.")
        if delete_autoexec_script(args.name, target_dir):
            log("OK", f"Removed {args.name} from {target_dir}")
        else:
            log("WARN", f"File not found: {target_dir}/{args.name}")


def cmd_doctor(args: argparse.Namespace) -> None:
    log("INFO", "Running Termux & Android Root diagnostics...")
    log("OK", f"Python: {sys.version.split()[0]}")
    log("OK", f"requests: {requests.__version__}")

    wake_bin = shutil.which("termux-wake-lock")
    log("OK" if wake_bin else "WARN", f"termux-wake-lock: {wake_bin or 'not found'}")

    su_bin = shutil.which("su")
    if not su_bin:
        log("ERR", "su binary: NOT FOUND (Root access required)")
        return
    log("OK", f"su binary: {su_bin}")

    android = AndroidController(dry_run=args.dry_run)
    rc, id_out, _ = android.run_root("id")
    if rc == 0 and "uid=0" in id_out:
        log("OK", f"Root shell: {id_out}")
    else:
        log("WARN", f"Root shell check returned rc={rc}: {id_out}")

    w, h = android.get_screen_resolution()
    log("OK", f"Screen resolution: {w}x{h}")

    pkgs = android.list_roblox_packages()
    if pkgs:
        log("OK", f"Installed Roblox packages ({len(pkgs)}): {', '.join(pkgs)}")
    else:
        log("WARN", "No Roblox packages detected via `pm list packages roblox`.")


GUI_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Roblox MultiHub — Termux</title>
<style>
  :root { --bg:#0f172a; --card:#1e293b; --muted:#94a3b8; --text:#f8fafc; --accent:#38bdf8; --ok:#22c55e; --warn:#f59e0b; --err:#ef4444; --border:#334155; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:system-ui,-apple-system,sans-serif; background:var(--bg); color:var(--text); padding:16px; }
  .wrap { max-width:820px; margin:0 auto; }
  h1 { font-size:1.35rem; margin:0 0 4px; }
  .sub { color:var(--muted); font-size:.82rem; margin-bottom:14px; word-break:break-all; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:16px; margin-bottom:14px; }
  .card-title { font-weight:700; margin-bottom:10px; display:flex; justify-content:space-between; align-items:center; }
  .grid2 { display:grid; grid-template-columns:1fr 1fr; gap:12px; }
  .grid3 { display:grid; grid-template-columns:1fr 1fr 1fr; gap:10px; }
  @media(max-width:600px){ .grid2, .grid3 { grid-template-columns:1fr; } }
  label { display:block; font-size:.78rem; color:var(--muted); margin-bottom:4px; }
  input[type=text], input[type=number], select, textarea { width:100%; padding:9px 10px; border-radius:8px; border:1px solid var(--border); background:#0b1220; color:var(--text); font-size:.9rem; }
  textarea { font-family:monospace; font-size:.78rem; resize:vertical; min-height:60px; }
  .chk { display:flex; align-items:center; gap:8px; font-size:.88rem; color:var(--text); cursor:pointer; }
  .chk input { width:auto; accent-color:var(--accent); }
  .acc { border:1px solid var(--border); border-radius:10px; padding:12px; margin-top:10px; background:#0b1220; }
  .acc-head { display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:8px; flex-wrap:wrap; }
  .row-actions { display:flex; gap:8px; flex-wrap:wrap; margin-top:12px; }
  button { border:0; border-radius:8px; padding:9px 14px; font-weight:600; cursor:pointer; font-size:.88rem; }
  .btn-primary { background:var(--accent); color:#082f49; }
  .btn-ok { background:var(--ok); color:#052e16; }
  .btn-warn { background:var(--warn); color:#451a03; }
  .btn-muted { background:#334155; color:var(--text); }
  .btn-err { background:var(--err); color:#fff; padding:6px 10px; font-size:.78rem; }
  .toast { padding:10px 12px; border-radius:8px; margin-bottom:12px; display:none; font-size:.9rem; }
  .toast.ok { display:block; background:#14532d; color:#bbf7d0; }
  .toast.err { display:block; background:#7f1d1d; color:#fecaca; }
  .badge { font-size:.78rem; color:var(--accent); }
</style>
</head>
<body>
<div class="wrap">
  <h1>Roblox MultiHub — Termux Control Panel</h1>
  <div class="sub">Config: <span id="cfgPath">...</span> | Packages: <span id="pkgList">...</span></div>
  <div id="toast" class="toast"></div>

  <div class="card">
    <div class="card-title"><span>Quick Controls (Live Device)</span></div>
    <div class="row-actions" style="margin-top:0;">
      <button class="btn-ok" type="button" onclick="runAction('launch_all')">Launch All</button>
      <button class="btn-primary" type="button" onclick="runAction('tile')">Tile Windows</button>
      <button class="btn-warn" type="button" onclick="runAction('stop_all')">Stop All</button>
    </div>
  </div>

  <div class="card">
    <div class="card-title"><span>Game &amp; Watchdog Settings</span></div>
    <div class="grid2">
      <div><label>Default Place ID</label><input id="place_id" type="number" placeholder="2753915549"></div>
      <div><label>VIP Link Code (optional)</label><input id="vip_link_code" type="text" placeholder="Leave blank for public"></div>
      <div><label>Check Interval (sec)</label><input id="check_interval_sec" type="number" min="5" value="60"></div>
      <div><label>Launch Delay (sec)</label><input id="launch_delay_sec" type="number" min="0" value="15"></div>
      <div><label>Script Load Grace (sec)</label><input id="launch_grace_sec" type="number" min="0" value="90"></div>
      <div><label>Auto-Relog Interval (min, 0=off)</label><input id="relog_interval_min" type="number" min="0" value="0"></div>
      <div>
        <label>Window Layout</label>
        <select id="window_layout">
          <option value="cascade">cascade (Staircase / ขั้นบันได)</option>
          <option value="grid">grid (Split tiles)</option>
        </select>
      </div>
    </div>
    <div class="grid2" style="margin-top:12px;">
      <label class="chk"><input id="auto_login" type="checkbox" checked> Auto-Login (Inject cookie + Auth Ticket on launch)</label>
      <label class="chk"><input id="force_landscape" type="checkbox" checked> Force Landscape before tiling windows</label>
    </div>
  </div>

  <div class="card">
    <div class="card-title">
      <span>Discord Webhook</span>
      <button class="btn-muted" type="button" onclick="testDiscord()">Test Discord</button>
    </div>
    <div style="margin-bottom:10px;">
      <label>Webhook URL</label>
      <input id="dc_webhook" type="text" placeholder="https://discord.com/api/webhooks/...">
    </div>
    <div class="grid3">
      <label class="chk"><input id="dc_start" type="checkbox" checked> Notify on Start</label>
      <label class="chk"><input id="dc_rejoin" type="checkbox" checked> Notify on Rejoin</label>
      <div><label>Status Report (min, 0=off)</label><input id="dc_status_min" type="number" min="0" value="0"></div>
    </div>
  </div>

  <div class="card">
    <div class="card-title">
      <span>Delta Auto-Execute (/sdcard/Delta/Autoexecute)</span>
      <button class="btn-muted" type="button" onclick="loadAutoexecList()">Refresh</button>
    </div>
    <div class="grid2" style="margin-bottom:8px;">
      <div><label>Autoexecute Folder</label><input id="ae_dir" type="text" value="/sdcard/Delta/Autoexecute"></div>
      <div><label>Existing Scripts (click to load)</label><select id="ae_files" onchange="loadAutoexecFile(this.value)"><option value="">-- New Script --</option></select></div>
    </div>
    <div style="margin-bottom:8px;">
      <label>Script Filename (e.g. autoexec.lua)</label>
      <input id="ae_name" type="text" value="autoexec.lua">
    </div>
    <div style="margin-bottom:8px;">
      <label>Lua Script</label>
      <textarea id="ae_code" placeholder='loadstring(game:HttpGet("https://..."))()' style="min-height:110px;"></textarea>
    </div>
    <div class="row-actions">
      <button class="btn-ok" type="button" onclick="saveAutoexec()">Save to Delta Autoexecute</button>
      <button class="btn-err" type="button" onclick="deleteAutoexec()">Delete Script</button>
    </div>
  </div>

  <div class="card">
    <div class="card-title">
      <span>Bulk Paste Cookies (1 line = 1 account)</span>
      <span class="badge" id="bulkCount">0 lines</span>
    </div>
    <textarea id="bulkCookies" placeholder="Paste cookies here, 1 cookie per line (e.g. 10 lines = 10 accounts)..." oninput="updateBulkCount()" style="min-height:92px;"></textarea>
    <div class="row-actions">
      <button class="btn-primary" type="button" onclick="importBulkCookies(true)">Replace &amp; Auto-Create Accounts</button>
      <button class="btn-muted" type="button" onclick="importBulkCookies(false)">Append to Accounts</button>
    </div>
  </div>

  <div class="card">
    <div class="card-title">
      <span>Accounts (<span id="accCount">0</span>)</span>
      <button class="btn-muted" type="button" onclick="addAccount()">+ Add Account</button>
    </div>
    <div id="accounts"></div>
    <div class="row-actions">
      <button class="btn-ok" type="button" onclick="saveConfig()">Save Config</button>
      <button class="btn-primary" type="button" onclick="testCookies()">Test Cookies</button>
    </div>
  </div>
</div>

<script>
let detectedPkgs = [];
function showToast(msg, ok=true){
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.className = 'toast ' + (ok ? 'ok' : 'err');
}
function updateAccCount(){
  document.getElementById('accCount').textContent = document.querySelectorAll('.acc').length;
}
function parseBulkLines(){
  const raw = document.getElementById('bulkCookies').value;
  const out = [];
  raw.split(/\r?\n/).forEach(l => {
    const t = l.trim();
    if (!t) return;
    const parts = t.split(/(?=_\|\s*WARNING:)/g);
    parts.forEach(p => {
      const s = p.trim();
      if (!s) return;
      const idx = s.indexOf('_|WARNING:');
      out.push(idx >= 0 ? s.slice(idx).trim() : s);
    });
  });
  return out;
}
function updateBulkCount(){
  const n = parseBulkLines().length;
  document.getElementById('bulkCount').textContent = n + (n === 1 ? ' account' : ' accounts');
}
async function importBulkCookies(replace){
  const cookies = parseBulkLines();
  if (!cookies.length) {
    showToast('Paste at least 1 cookie line first.', false);
    return;
  }
  const wrap = document.getElementById('accounts');
  if (replace) wrap.innerHTML = '';
  const startIdx = wrap.children.length;
  cookies.forEach((cookie, i) => {
    const num = startIdx + i + 1;
    const defaultPkg = detectedPkgs[startIdx + i] || (num === 1 ? 'com.roblox.client' : `com.roblox.clien${num - 1}`);
    addAccount({enabled:true, label:`Acc-${num}`, package:defaultPkg, place_id:null, cookie}, num);
  });
  updateAccCount();
  showToast(`Imported ${cookies.length} account(s). Testing cookies...`, true);
  await testCookies();
}
function addAccount(acc = {enabled:true, label:'', package:'com.roblox.client', place_id:null, cookie:''}, idx = null){
  const wrap = document.getElementById('accounts');
  const div = document.createElement('div');
  div.className = 'acc';
  const n = idx !== null ? idx : wrap.children.length + 1;
  const datalistOpts = detectedPkgs.map(p => `<option value="${p}">`).join('');
  const enabled = acc.enabled !== false;
  div.innerHTML = `
    <div class="acc-head">
      <label class="chk"><input class="f-enabled" type="checkbox" ${enabled ? 'checked' : ''}> <strong>Account #${n}</strong></label>
      <span class="badge acc-status"></span>
      <button class="btn-err" type="button" onclick="this.closest('.acc').remove();updateAccCount()">Remove</button>
    </div>
    <div class="grid3">
      <div><label>Label</label><input class="f-label" type="text" value="${acc.label || 'Acc-' + n}"></div>
      <div><label>Android Package</label><input class="f-pkg" type="text" list="rbx-pkgs" value="${acc.package || 'com.roblox.client'}"><datalist id="rbx-pkgs">${datalistOpts}</datalist></div>
      <div><label>Place ID Override (optional)</label><input class="f-place" type="number" placeholder="Use default" value="${acc.place_id || ''}"></div>
    </div>
    <div style="margin-top:8px;">
      <label>.ROBLOSECURITY Cookie</label>
      <textarea class="f-cookie" placeholder="_|WARNING:-DO-NOT-SHARE-THIS...">${acc.cookie || ''}</textarea>
    </div>`;
  wrap.appendChild(div);
  updateAccCount();
}
function collectPayload(){
  const accounts = [...document.querySelectorAll('.acc')].map(el => {
    const pVal = el.querySelector('.f-place').value.trim();
    return {
      enabled: el.querySelector('.f-enabled').checked,
      label: el.querySelector('.f-label').value.trim(),
      package: el.querySelector('.f-pkg').value.trim(),
      place_id: pVal ? Number(pVal) : null,
      cookie: el.querySelector('.f-cookie').value.trim(),
    };
  });
  return {
    place_id: Number(document.getElementById('place_id').value),
    vip_link_code: document.getElementById('vip_link_code').value.trim(),
    check_interval_sec: Number(document.getElementById('check_interval_sec').value),
    launch_delay_sec: Number(document.getElementById('launch_delay_sec').value),
    launch_grace_sec: Number(document.getElementById('launch_grace_sec').value),
    relog_interval_min: Number(document.getElementById('relog_interval_min').value),
    auto_login: document.getElementById('auto_login').checked,
    force_landscape: document.getElementById('force_landscape').checked,
    window_layout: document.getElementById('window_layout').value,
    discord: {
      webhook_url: document.getElementById('dc_webhook').value.trim(),
      notify_on_start: document.getElementById('dc_start').checked,
      notify_on_rejoin: document.getElementById('dc_rejoin').checked,
      status_interval_min: Number(document.getElementById('dc_status_min').value),
    },
    accounts,
  };
}
async function load(){
  const res = await fetch('/api/config');
  const data = await res.json();
  document.getElementById('cfgPath').textContent = data.config_path;
  detectedPkgs = data.packages || [];
  document.getElementById('pkgList').textContent = detectedPkgs.length ? detectedPkgs.join(', ') : 'None';
  const cfg = data.config || {};
  document.getElementById('place_id').value = cfg.place_id || '';
  document.getElementById('vip_link_code').value = cfg.vip_link_code || '';
  document.getElementById('check_interval_sec').value = cfg.check_interval_sec ?? 60;
  document.getElementById('launch_delay_sec').value = cfg.launch_delay_sec ?? 15;
  document.getElementById('launch_grace_sec').value = cfg.launch_grace_sec ?? 90;
  document.getElementById('relog_interval_min').value = cfg.relog_interval_min ?? 0;
  document.getElementById('auto_login').checked = cfg.auto_login !== false;
  document.getElementById('force_landscape').checked = cfg.force_landscape !== false;
  document.getElementById('window_layout').value = cfg.window_layout || 'cascade';
  const dc = cfg.discord || {};
  document.getElementById('dc_webhook').value = dc.webhook_url || '';
  document.getElementById('dc_start').checked = dc.notify_on_start !== false;
  document.getElementById('dc_rejoin').checked = dc.notify_on_rejoin !== false;
  document.getElementById('dc_status_min').value = dc.status_interval_min ?? 0;
  document.getElementById('accounts').innerHTML = '';
  (cfg.accounts || []).forEach((a, i) => addAccount(a, i + 1));
}
async function saveConfig(){
  const res = await fetch('/api/config', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify(collectPayload()),
  });
  const data = await res.json();
  showToast(data.message || (res.ok ? 'Saved!' : 'Error'), res.ok);
}
async function testCookies(){
  showToast('Testing cookies...', true);
  const res = await fetch('/api/test-cookies', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify(collectPayload()),
  });
  const data = await res.json();
  const cards = [...document.querySelectorAll('.acc')];
  (data.results || []).forEach((r, i) => {
    if (cards[i]) {
      const st = cards[i].querySelector('.acc-status');
      st.textContent = r.ok ? `OK: ${r.username} (${r.user_id})` : 'INVALID COOKIE';
      st.style.color = r.ok ? '#22c55e' : '#ef4444';
    }
  });
  showToast('Cookie check complete.', true);
}
async function testDiscord(){
  showToast('Sending test message to Discord...', true);
  const res = await fetch('/api/test-discord', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify(collectPayload()),
  });
  const data = await res.json();
  showToast(data.message, res.ok);
}
async function runAction(action){
  showToast('Running ' + action + '...', true);
  const res = await fetch('/api/action', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({action}),
  });
  const data = await res.json();
  showToast(data.message, res.ok);
}
async function loadAutoexecList(){
  const dir = document.getElementById('ae_dir').value.trim();
  const res = await fetch('/api/autoexec?dir=' + encodeURIComponent(dir));
  const data = await res.json();
  const sel = document.getElementById('ae_files');
  sel.innerHTML = '<option value="">-- New Script --</option>' +
    (data.files || []).map(f => `<option value="${f}">${f}</option>`).join('');
}
async function loadAutoexecFile(name){
  if (!name) {
    document.getElementById('ae_name').value = 'autoexec.lua';
    document.getElementById('ae_code').value = '';
    return;
  }
  const dir = document.getElementById('ae_dir').value.trim();
  const res = await fetch('/api/autoexec?dir=' + encodeURIComponent(dir) + '&file=' + encodeURIComponent(name));
  const data = await res.json();
  document.getElementById('ae_name').value = name;
  document.getElementById('ae_code').value = data.content || '';
}
async function saveAutoexec(){
  const payload = {
    dir: document.getElementById('ae_dir').value.trim(),
    filename: document.getElementById('ae_name').value.trim(),
    content: document.getElementById('ae_code').value,
  };
  const res = await fetch('/api/autoexec', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify(payload),
  });
  const data = await res.json();
  showToast(data.message, res.ok);
  if (res.ok) await loadAutoexecList();
}
async function deleteAutoexec(){
  const payload = {
    dir: document.getElementById('ae_dir').value.trim(),
    filename: document.getElementById('ae_name').value.trim(),
    delete: true,
  };
  const res = await fetch('/api/autoexec', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify(payload),
  });
  const data = await res.json();
  showToast(data.message, res.ok);
  if (res.ok) {
    document.getElementById('ae_code').value = '';
    await loadAutoexecList();
  }
}
load();
loadAutoexecList();
</script>
</body>
</html>
"""


def cmd_gui(args: argparse.Namespace) -> None:
    cfg_path: Path = args.config
    android = AndroidController(dry_run=args.dry_run)
    roblox = RobloxClient()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *msg_args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/":
                body = GUI_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path == "/api/config":
                raw_cfg: dict[str, Any] = {}
                if cfg_path.exists():
                    with cfg_path.open("r", encoding="utf-8") as f:
                        raw_cfg = json.load(f)
                pkgs = android.list_roblox_packages() if not args.dry_run else ["com.roblox.client"]
                self._send_json(200, {"config_path": str(cfg_path), "config": raw_cfg, "packages": pkgs})
                return

            if self.path.startswith("/api/autoexec"):
                from urllib.parse import parse_qs, urlparse
                qs = parse_qs(urlparse(self.path).query)
                ae_dir = (qs.get("dir") or ["/sdcard/Delta/Autoexecute"])[0]
                ae_file = (qs.get("file") or [""])[0]
                if ae_file:
                    target = _autoexec_dir(ae_dir) / Path(ae_file).name
                    content = target.read_text(encoding="utf-8") if target.exists() else ""
                    self._send_json(200, {"file": ae_file, "content": content})
                else:
                    self._send_json(200, {"dir": ae_dir, "files": list_autoexec_files(ae_dir)})
                return

            if self.path == "/api/autoexec":
                ae_dir = str(payload.get("dir") or "/sdcard/Delta/Autoexecute").strip()
                ae_name = str(payload.get("filename") or "autoexec.lua").strip()
                if payload.get("delete"):
                    ok = delete_autoexec_script(ae_name, ae_dir)
                    self._send_json(200 if ok else 404, {"message": f"Deleted {ae_name}" if ok else f"Not found: {ae_name}"})
                else:
                    dest = write_autoexec_script(ae_name, str(payload.get("content") or ""), ae_dir)
                    log("OK", f"Saved Delta Autoexecute script -> {dest}")
                    self._send_json(200, {"message": f"Saved script to {dest}"})
                return

            self._send_json(404, {"error": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length).decode("utf-8")
            try:
                payload = json.loads(raw_body)
            except json.JSONDecodeError as exc:
                self._send_json(400, {"message": f"Invalid JSON: {exc}"})
                return

            if self.path == "/api/config":
                try:
                    if int(payload.get("place_id", 0)) <= 0:
                        raise ValueError("Place ID must be a positive number.")
                    if payload.get("window_layout") not in ("grid", "cascade"):
                        raise ValueError("Window Layout must be 'grid' or 'cascade'.")
                    accounts = payload.get("accounts") or []
                    if not accounts:
                        raise ValueError("Add at least one account.")
                    for idx, acc in enumerate(accounts, start=1):
                        if not acc.get("package") or not acc.get("cookie"):
                            raise ValueError(f"Account #{idx} requires both package and cookie.")
                    cfg_path.parent.mkdir(parents=True, exist_ok=True)
                    with cfg_path.open("w", encoding="utf-8") as f:
                        json.dump(payload, f, indent=2, ensure_ascii=False)
                    log("OK", f"Saved config via Web GUI -> {cfg_path}")
                    self._send_json(200, {"message": f"Saved to {cfg_path}"})
                except Exception as exc:
                    self._send_json(400, {"message": str(exc)})
                return

            if self.path == "/api/test-cookies":
                results = []
                for acc in payload.get("accounts") or []:
                    res = roblox.validate_cookie(str(acc.get("cookie") or ""))
                    if res:
                        results.append({"ok": True, "user_id": res[0], "username": res[1]})
                    else:
                        results.append({"ok": False})
                self._send_json(200, {"results": results})
                return

            if self.path == "/api/test-discord":
                dc_raw = payload.get("discord") or {}
                url = str(dc_raw.get("webhook_url") or "").strip()
                if not url:
                    self._send_json(400, {"message": "Please enter a Discord Webhook URL first."})
                    return
                notifier = DiscordNotifier(DiscordConfig(webhook_url=url))
                ok = notifier.send_embed("Test Webhook", "Termux Roblox MultiHub connected successfully!", color=0x22C55E)
                self._send_json(200 if ok else 502, {"message": "Discord test sent!" if ok else "Discord webhook failed."})
                return

            if self.path == "/api/action":
                action = payload.get("action")
                try:
                    cfg = load_config(cfg_path)
                except Exception as exc:
                    self._send_json(400, {"message": f"Save valid config first: {exc}"})
                    return
                enabled_accs = [a for a in cfg.accounts if a.enabled]
                if action == "stop_all":
                    for a in enabled_accs:
                        android.force_stop(a.package)
                    self._send_json(200, {"message": f"Stopped {len(enabled_accs)} instance(s)."})
                    return
                if action == "tile":
                    android.enable_freeform_support()
                    android.tile_windows([a.package for a in enabled_accs], cfg.window_layout, force_landscape=cfg.force_landscape)
                    self._send_json(200, {"message": f"Tiled windows ({cfg.window_layout})."})
                    return
                if action == "launch_all":
                    android.enable_freeform_support()
                    for idx, a in enumerate(enabled_accs):
                        t_place = a.place_id or cfg.place_id
                        android.grant_permissions(a.package)
                        android.force_stop(a.package)
                        time.sleep(1.0)
                        if cfg.auto_login and not android.inject_cookie(a.package, a.cookie):
                            log("ERR", f"[{a.label}] Cookie injection failed for {a.package}; skipping launch.")
                            continue
                        android.launch_game(a.package, t_place, cfg.vip_link_code)
                        if idx < len(enabled_accs) - 1 and cfg.launch_delay_sec > 0:
                            time.sleep(cfg.launch_delay_sec)
                    android.tile_after_launch([a.package for a in enabled_accs], cfg.window_layout, force_landscape=cfg.force_landscape)
                    self._send_json(200, {"message": f"Launched {len(enabled_accs)} instance(s)."})
                    return
                self._send_json(400, {"message": f"Unknown action: {action}"})
                return

            if self.path == "/api/autoexec":
                ae_dir = str(payload.get("dir") or "/sdcard/Delta/Autoexecute").strip()
                ae_name = str(payload.get("filename") or "autoexec.lua").strip()
                if payload.get("delete"):
                    ok = delete_autoexec_script(ae_name, ae_dir)
                    self._send_json(200 if ok else 404, {"message": f"Deleted {ae_name}" if ok else f"Not found: {ae_name}"})
                else:
                    dest = write_autoexec_script(ae_name, str(payload.get("content") or ""), ae_dir)
                    log("OK", f"Saved Delta Autoexecute script -> {dest}")
                    self._send_json(200, {"message": f"Saved script to {dest}"})
                return

            self._send_json(404, {"error": "Not found"})

    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = f"http://127.0.0.1:{args.port}"
    log("OK", f"Web Config GUI running at {url}")
    log("INFO", f"Editing config file: {cfg_path}")
    log("INFO", "Press Ctrl+C when done saving.")

    def _open_browser() -> None:
        rc, _, _ = android.run_root(f'am start --user 0 -a android.intent.action.VIEW -d "{url}"')
        if rc == 0:
            return
        try:
            subprocess.run(["termux-open-url", url], capture_output=True, timeout=5)
            return
        except (FileNotFoundError, subprocess.SubprocessError):
            pass
        webbrowser.open(url)

    if not args.no_open and not args.dry_run:
        timer = threading.Timer(0.5, _open_browser)
        timer.daemon = True
        timer.start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        log("INFO", "Web Config GUI stopped.")


def default_config_path() -> Path:
    """Prefer /sdcard/RobloxManager/config.json if it exists, else ./config.json."""
    shared = Path("/sdcard/RobloxManager/config.json")
    if shared.exists():
        return shared
    return Path(__file__).resolve().parent / "config.json"


def parse_args() -> argparse.Namespace:
    default_cfg = default_config_path()

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "-c",
        "--config",
        type=Path,
        default=default_cfg,
        help="Path to config.json (default: ./config.json)",
    )
    common.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview su commands without executing Android actions.",
    )

    parser = argparse.ArgumentParser(
        prog="rbx",
        parents=[common],
        description="Termux Roblox Multi-Instance Auto-Rejoin & Floating Window Manager",
    )
    sub = parser.add_subparsers(dest="command")

    p_start = sub.add_parser("start", aliases=["run"], parents=[common], help="Start the auto-rejoin watchdog loop (default)")
    p_start.set_defaults(func=cmd_start)

    p_status = sub.add_parser("status", parents=[common], help="Check cookies, live presence, and rejoin counts")
    p_status.set_defaults(func=cmd_status)

    p_tile = sub.add_parser("tile", parents=[common], help="Re-tile active Roblox floating windows now")
    p_tile.add_argument("layout", nargs="?", choices=["grid", "cascade"], help="Override window layout")
    p_tile.set_defaults(func=cmd_tile)

    p_launch = sub.add_parser("launch", parents=[common], help="Force-stop and launch one or all accounts")
    p_launch.add_argument("target", nargs="?", default="all", help="Account label, package, or 'all' (default: all)")
    p_launch.add_argument("--no-tile", action="store_true", help="Skip window tiling after launch")
    p_launch.set_defaults(func=cmd_launch)

    p_stop = sub.add_parser("stop", parents=[common], help="Force-stop one or all Roblox instances")
    p_stop.add_argument("target", nargs="?", default="all", help="Account label, package, or 'all' (default: all)")
    p_stop.set_defaults(func=cmd_stop)

    p_ticket = sub.add_parser("ticket", parents=[common], help="Generate rbx-authentication-ticket for an account")
    p_ticket.add_argument("target", help="Account label or package")
    p_ticket.set_defaults(func=cmd_ticket)

    p_logs = sub.add_parser("logs", parents=[common], help="Show recent events from state.db")
    p_logs.add_argument("limit", nargs="?", type=int, default=20, help="Number of events to show (default: 20)")
    p_logs.set_defaults(func=cmd_logs)

    p_config = sub.add_parser("config", parents=[common], help="Show or edit config.json")
    p_config.add_argument("--edit", action="store_true", help="Open config.json in $EDITOR / nano")
    p_config.set_defaults(func=cmd_config)

    p_doctor = sub.add_parser("doctor", parents=[common], help="Check Termux, root, screen size, and installed APKs")
    p_doctor.set_defaults(func=cmd_doctor)

    p_gui = sub.add_parser("gui", aliases=["web"], parents=[common], help="Open easy Web Config GUI in browser")
    p_gui.add_argument("--port", type=int, default=8787, help="Local port for Web GUI (default: 8787)")
    p_gui.add_argument("--no-open", action="store_true", help="Do not auto-open browser")
    p_gui.set_defaults(func=cmd_gui)

    p_login = sub.add_parser("login", parents=[common], help="Inject cookie into app WebView DB & verify ticket")
    p_login.add_argument("target", nargs="?", default="all", help="Account label, package, or 'all' (default: all)")
    p_login.set_defaults(func=cmd_login)

    p_grant = sub.add_parser("grant", parents=[common], help="Grant storage/overlay permissions to clones (no popups)")
    p_grant.add_argument("target", nargs="?", default="all", help="Account label, package, or 'all' (default: all)")
    p_grant.set_defaults(func=cmd_grant)

    p_opt = sub.add_parser("optimize", parents=[common], help="Disable Play Store/GMS, set Not Optimized & Unrestricted Data")
    p_opt.set_defaults(func=cmd_optimize)

    p_ae = sub.add_parser("autoexec", aliases=["ae"], parents=[common], help="Manage Delta Autoexecute Lua scripts")
    p_ae.add_argument("action", choices=["list", "set", "rm"], help="list, set, or rm scripts")
    p_ae.add_argument("name", nargs="?", default="", help="Script filename (e.g. autoexec.lua)")
    p_ae.add_argument("--file", dest="script_file", default="", help="Source .lua file path for 'set'")
    p_ae.add_argument("--dir", default="/sdcard/Delta/Autoexecute", help="Delta Autoexecute folder")
    p_ae.set_defaults(func=cmd_autoexec)

    return parser.parse_args()


def main() -> None:
    args = parse_args()
    func = getattr(args, "func", cmd_start)
    try:
        func(args)
    except Exception as exc:
        log("ERR", f"{exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()
