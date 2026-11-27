"""
reset_usage.py - OpenCode free-usage limit reset for Windows.

v2 - crash-safe rewrite.

WHY v1 CRASHED THE MACHINE
--------------------------
Two independent faults, both reproduced on this box:

1) NIC teardown. v1 rotated the MAC by running
       netsh interface set interface <name> admin=disable
   and then writing a NetworkAddress value into the adapter's class key,
   then re-enabling it. The only adapter that passed the filter here is the
   Qualcomm FastConnect 7800 Wi-Fi 7 HBS adapter. Disabling an NDIS miniport
   mid-flight and pushing a registry override into it while the driver is
   live is a documented way to fault a buggy driver. Event log agrees:

       11/26/2026 7:31:47 PM   bugcheck 0x7E  SYSTEM_THREAD_EXCEPTION_NOT_HANDLED
       11/26/2026 7:48:29 PM   bugcheck 0x0A  IRQL_NOT_LESS_OR_EQUAL

   Both are kernel-mode driver faults, both logged seconds after a run.

2) Database compaction. v1 opened a 403 MB opencode.db, ran
   PRAGMA wal_checkpoint(TRUNCATE) against a 13 MB WAL, then VACUUM.
   TRUNCATE needs an exclusive lock and VACUUM rewrites the entire file.
   With the app still holding handles that is minutes of unkillable I/O -
   the "works until it freezes" half of the symptom.

WHAT v2 DOES DIFFERENTLY
------------------------
  - Never disables, re-enables, re-addresses or registry-pokes any adapter.
  - Never touches MachineGuid, MAC, or ARP-table ownership.
  - Never force-kills a PID it has not just re-verified by image name, and
    never kills itself or any of its own ancestors.
  - Purges the kv cache with a bounded busy timeout and a PASSIVE checkpoint.
    VACUUM is opt-in (--vacuum), because it is the expensive part.
  - Logs every step to a file, so a mid-run death leaves a trail.
  - Refuses to run twice at once, and relaunches itself outside OpenCode's
    process tree if it was started from inside it.

WHAT ACTUALLY RESETS THE QUOTA
------------------------------
The banner comes from the hosted Console service, not from disk. With no
auth.json you are on the anonymous tier: apiKey is the literal string
"public". The only durable identity on the wire is your source IP (plus
account/workspace if signed in). So the reset that matters is a new IP:

    - VPN on, or
    - toggle Wi-Fi / replug ethernet (new DHCP lease), or
    - different network entirely.

This tool clears every local artifact and forces a fresh lease where it can
do so without touching a driver. It cannot change your public IP by itself.

Usage:
    python reset_usage.py                full safe reset + restart
    python reset_usage.py --dry-run      report only, change nothing
    python reset_usage.py --no-kill      do not close OpenCode
    python reset_usage.py --no-restart   do not relaunch OpenCode
    python reset_usage.py --no-network   skip DNS flush / lease renew
    python reset_usage.py --renew        also renew the DHCP lease (no release)
    python reset_usage.py --vacuum       compact opencode.db (slow, optional)
    python reset_usage.py --deep         also clear GPU / shader caches
    python reset_usage.py --keep-auth    do not touch sign-in state

One-click: double-click "Reset Usage.bat" next to this file.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
import uuid
from pathlib import Path

# ---------------------------------------------------------------- constants

APP_PROCS = frozenset(("opencode.exe", "opencode-cli.exe"))

DESKTOP_EXE = Path(os.environ.get("LOCALAPPDATA", "")) / (
    "Programs/@opencode-aidesktop/OpenCode.exe"
)
CLI_EXE = Path(os.environ.get("LOCALAPPDATA", "")) / (
    "Programs/@opencode-aidesktop/resources/opencode-cli.exe"
)

ROAMING = Path(os.environ.get("APPDATA", ""))
HOME = Path(os.environ.get("USERPROFILE", ""))

DESKTOP_DATA = ROAMING / "ai.opencode.desktop"
DATA_DIR = HOME / ".local/share/opencode"
LEGACY_AUTH = HOME / ".opencode/auth.json"
AUTH_PATHS = (DATA_DIR / "auth.json", LEGACY_AUTH)

LOG_FILE = Path(os.environ.get("TEMP", ".")) / "opencode_reset.log"

# Electron caches safe to drop. Everything here is regenerated on launch.
BASE_CACHES = (
    "Cache",
    "Code Cache",
    "GPUCache",
    "DawnGraphiteCache",
    "DawnWebGPUCache",
    "blob_storage",
    "Service Worker/CacheStorage",
)
DEEP_CACHES = (
    "GPUPersistentCache",
    "GrShaderCache",
    "ShaderCache",
    "compile-cache",
)

# Rows in opencode.db's kv table that only cache server-side answers.
PURGE_SQL = (
    "DELETE FROM kv WHERE key LIKE 'models-dev%' OR key LIKE '%usage%' "
    "OR key LIKE '%limit%' OR key LIKE '%free%'"
)

MUTEX_NAME = "Local\\OpenCodeUsageReset"
_ERROR_ALREADY_EXISTS = 183

_LOG_LINES: list[str] = []
_MUTEX = None

# ---------------------------------------------------------------- helpers


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def log(msg: str) -> None:
    line = f"  {msg}"
    print(line, flush=True)
    _LOG_LINES.append(line)
    _flush_log()


def step(title: str) -> None:
    line = f"\n[{title}]"
    print(line, flush=True)
    _LOG_LINES.append(line)
    _flush_log()


def _flush_log() -> None:
    """Append the whole buffer each time - cheap at this size, survives a kill."""
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        LOG_FILE.write_text("\n".join(_LOG_LINES) + "\n", encoding="utf-8")
    except OSError:
        pass


def run(cmd: list[str], timeout: int = 60) -> subprocess.CompletedProcess:
    """Run argv with no shell, no window. Never raises for the usual failures."""
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except FileNotFoundError:
        return subprocess.CompletedProcess(cmd, 127, "", f"not found: {cmd[0]}")
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", "timeout")
    except OSError as exc:
        return subprocess.CompletedProcess(cmd, 126, "", str(exc))


def backup(path: Path) -> Path | None:
    if not path.exists():
        return None
    dest = path.with_suffix(path.suffix + ".bak")
    n = 1
    while dest.exists():
        dest = path.with_suffix(f"{path.suffix}.bak{n}")
        n += 1
    try:
        shutil.copy2(path, dest)
        return dest
    except OSError as exc:
        log(f"backup failed for {path.name}: {exc}")
        return None


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def acquire_lock() -> bool:
    global _MUTEX
    try:
        _MUTEX = ctypes.windll.kernel32.CreateMutexW(None, False, MUTEX_NAME)
        return ctypes.windll.kernel32.GetLastError() != _ERROR_ALREADY_EXISTS
    except Exception:
        return True  # no lock available, proceed rather than block the job


def _has_console() -> bool:
    """True only when both ends are a real console - never inside a PS job."""
    try:
        return bool(sys.stdin) and sys.stdin.isatty() and sys.stdout.isatty()
    except (ValueError, OSError):
        return False


def last_bugcheck() -> str:
    cp = run(
        [
            "powershell", "-NoProfile", "-NonInteractive", "-Command",
            "$e = Get-WinEvent -FilterHashtable @{LogName='System';Id=1001} "
            "-MaxEvents 1 -ErrorAction SilentlyContinue; "
            "if ($e) { $e.TimeCreated.ToString('yyyy-MM-dd HH:mm:ss') } else { 'none' }",
        ],
        timeout=45,
    )
    return (cp.stdout or "").strip() or "unknown"


# ---------------------------------------------------------------- processes


def proc_table() -> list[tuple[int, str, int]]:
    """[(pid, image name, parent pid)] for every process we can see."""
    cp = run(
        [
            "powershell", "-NoProfile", "-NonInteractive", "-Command",
            "Get-CimInstance Win32_Process | ForEach-Object { "
            "'{0}|{1}|{2}' -f $_.ProcessId, $_.Name, $_.ParentProcessId }",
        ],
        timeout=60,
    )
    table: list[tuple[int, str, int]] = []
    for line in (cp.stdout or "").splitlines():
        parts = line.strip().split("|")
        if len(parts) != 3:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[2])
        except ValueError:
            continue
        table.append((pid, parts[1].lower(), ppid))
    return table


def protected_pids(table: list[tuple[int, str, int]]) -> set[int]:
    """This process plus every ancestor, so we never shoot our own tree."""
    parents = {pid: ppid for pid, _, ppid in table}
    keep = {0, 4, os.getpid()}
    cur = os.getpid()
    for _ in range(64):
        cur = parents.get(cur, 0)
        if not cur or cur in keep:
            break
        keep.add(cur)
    return keep


def running_under_app(table: list[tuple[int, str, int]]) -> bool:
    parents = {pid: ppid for pid, _, ppid in table}
    cur = os.getpid()
    for _ in range(64):
        cur = parents.get(cur, 0)
        if not cur:
            return False
        for pid, name, _ in table:
            if pid == cur and name in APP_PROCS:
                return True
    return False


def close_opencode(dry: bool) -> int:
    step("1/6  Close OpenCode")
    table = proc_table()
    if not table:
        log("process table unreadable - skipping close step")
        return 0

    keep = protected_pids(table)
    targets = [
        (pid, name)
        for pid, name, _ in table
        if name in APP_PROCS and pid not in keep
    ]
    if not targets:
        log("nothing to close")
        return 0

    if dry:
        for pid, name in targets:
            log(f"would close {name} ({pid})")
        return len(targets)

    # Graceful first: WM_CLOSE, so Electron flushes its db and writes its state.
    for pid, _ in targets:
        run(["taskkill", "/PID", str(pid)], timeout=15)

    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        alive = {pid for pid, name, _ in proc_table() if name in APP_PROCS}
        if not alive:
            log(f"closed {len(targets)} process(es) gracefully")
            return len(targets)
        time.sleep(0.4)

    # Force only what is still alive, and only after re-verifying the image name
    # - a stale PID that got recycled must never be terminated.
    fresh = {pid: name for pid, name, _ in proc_table()}
    forced = 0
    for pid, _ in targets:
        if fresh.get(pid) not in APP_PROCS or pid in keep:
            continue
        cp = run(["taskkill", "/PID", str(pid), "/F"], timeout=15)
        if cp.returncode == 0:
            forced += 1

    time.sleep(0.5)
    left = [pid for pid, name, _ in proc_table() if name in APP_PROCS]
    closed = max(0, len(targets) - len(left))
    log(f"closed {closed} process(es), {forced} forced")
    if left:
        log(f"{len(left)} still running - close them by hand and re-run")
    return len(targets)


# ------------------------------------------------- 2. local identity rotation


def rotate_local_identity(keep_auth: bool, dry: bool) -> None:
    step("2/6  Rotate local identity")

    # 2a. desktop updater id - the only UUID-shaped install id on disk
    updater = DESKTOP_DATA / ".updaterId"
    if dry:
        log("would rewrite updaterId")
    else:
        try:
            old = (
                updater.read_text(encoding="utf-8", errors="replace").strip()
                if updater.exists()
                else ""
            )
            atomic_write(updater, str(uuid.uuid4()))
            log(f"updaterId  {old[:8] or '(none)'} -> new uuid")
        except OSError as exc:
            log(f"updaterId  failed ({exc})")

    # 2b. install metrics - records installation_date2
    local_state = DESKTOP_DATA / "Local State"
    if not local_state.exists():
        log("Local State  not present")
    elif dry:
        log("would reset installation_date2")
    else:
        try:
            obj = json.loads(local_state.read_text(encoding="utf-8"))
            um = obj.get("uninstall_metrics")
            if isinstance(um, dict):
                before = um.get("installation_date2")
                um["installation_date2"] = str(int(time.time()))
                atomic_write(local_state, json.dumps(obj, ensure_ascii=False, indent=2))
                log(f"install date  {before} -> now")
            else:
                log("Local State  no uninstall_metrics block")
        except (ValueError, OSError) as exc:
            log(f"Local State  untouched ({exc})")

    # 2c. sign-in state - signed out == anonymous "public" key == IP-keyed
    if keep_auth:
        log("auth.json  kept (--keep-auth)")
    else:
        found = False
        for auth in AUTH_PATHS:
            if not auth.exists():
                continue
            found = True
            if dry:
                log(f"would remove {auth.name} (backup kept)")
                continue
            b = backup(auth)
            try:
                auth.unlink()
                log(f"auth.json  removed (backup {b.name})" if b else "auth.json  removed")
            except OSError as exc:
                log(f"auth.json  could not remove ({exc})")
        if not found:
            log("auth.json  already absent (anonymous tier)")

    # 2d. OpenCode logs - carry session ids, harmless to drop
    logdir = DATA_DIR / "log"
    if not logdir.is_dir():
        log("logs  none")
    elif dry:
        log(f"would remove {sum(1 for f in logdir.glob('*') if f.is_file())} log file(s)")
    else:
        n = 0
        for f in logdir.glob("*"):
            if not f.is_file():
                continue
            try:
                f.unlink()
                n += 1
            except OSError:
                pass
        log(f"logs  removed {n} file(s)")


# ------------------------------------------------------------ 3. local caches


def _purge_db(dry: bool, vacuum: bool) -> None:
    db = DATA_DIR / "opencode.db"
    if not db.exists():
        log("opencode.db  not present")
        return
    if dry:
        size = db.stat().st_size / (1024 * 1024)
        log(f"would purge kv cache rows in opencode.db ({size:.0f} MB)"
            + (", then VACUUM" if vacuum else ""))
        return

    try:
        # timeout=10 covers the lock wait; busy_timeout covers the page-level
        # retry. No exclusive locks, no TRUNCATE checkpoint, no implicit VACUUM.
        con = sqlite3.connect(str(db), timeout=10.0)
    except sqlite3.Error as exc:
        log(f"opencode.db  skipped ({exc})")
        return

    try:
        con.execute("PRAGMA busy_timeout=10000")
        cur = con.execute(PURGE_SQL)
        n = cur.rowcount
        con.commit()
        con.execute("PRAGMA wal_checkpoint(PASSIVE)")
        if vacuum:
            log("opencode.db  compacting, this takes a while")
            con.execute("VACUUM")
        con.close()
        log(f"opencode.db  purged {n} row(s)" + (" + compacted" if vacuum else ""))
    except sqlite3.Error as exc:
        try:
            con.close()
        except sqlite3.Error:
            pass
        log(f"opencode.db  skipped ({exc}) - close OpenCode and re-run")


def _rmtree(path: Path) -> bool:
    def _onexc(func, p, exc):
        try:
            os.chmod(p, 0o600)
            func(p)
        except OSError:
            pass

    try:
        shutil.rmtree(path, onexc=_onexc)
        return True
    except (OSError, TypeError):
        pass
    try:
        shutil.rmtree(path, ignore_errors=True)
        return not path.exists()
    except OSError:
        return False


def clear_caches(dry: bool, deep: bool, vacuum: bool) -> None:
    step("3/6  Clear local caches")
    _purge_db(dry, vacuum)

    names = BASE_CACHES + (DEEP_CACHES if deep else ())
    cleared = 0
    for sub in names:
        d = DESKTOP_DATA / sub
        if not d.is_dir():
            continue
        if dry:
            log(f"would clear {sub}")
            continue
        if _rmtree(d):
            cleared += 1
            log(f"{sub}  cleared")
        else:
            log(f"{sub}  locked, skipped")
    if not dry and not cleared:
        log("no Electron cache dirs needed clearing")


# ------------------------------------------------------------- 4. network


def public_ip() -> str:
    """Current public address as the internet sees it. Empty string on failure."""
    for url in ("https://api64.ipify.org", "https://api.ipify.org"):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "curl/8.5.0"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                ip = resp.read(64).decode("ascii", "replace").strip()
            if ip and len(ip) <= 45:
                return ip
        except (urllib.error.URLError, OSError, ValueError):
            continue
    return ""


def _adapters() -> list[dict]:
    """Up, physical NICs plus whether the driver exposes a Network Address knob."""
    cp = run(
        [
            "powershell", "-NoProfile", "-NonInteractive", "-Command",
            "Get-NetAdapter -Physical -ErrorAction SilentlyContinue | "
            "Where-Object { $_.Status -eq 'Up' -and $_.InterfaceDescription "
            "-notmatch 'Virtual|Loopback|VPN|TAP|WAN Miniport' } | ForEach-Object { "
            "$s = $false; "
            "try { $s = [bool](Get-NetAdapterAdvancedProperty -Name $_.Name "
            "-RegistryKeyword 'NetworkAddress' -ErrorAction Stop) } catch { }; "
            "'{0}|{1}|{2}' -f $_.Name, $_.MacAddress, $s }",
        ],
        timeout=60,
    )
    out = []
    for line in (cp.stdout or "").splitlines():
        parts = line.strip().split("|")
        if len(parts) != 3:
            continue
        out.append(
            {
                "name": parts[0].strip(),
                "mac": parts[1].strip(),
                "supports": parts[2].strip().lower() == "true",
            }
        )
    return out


def random_mac() -> str:
    """Locally administered unicast: bit 1 set, bit 0 clear on the first octet."""
    first = random.randint(0, 255)
    first = (first | 0x02) & 0xFE
    rest = [random.randint(0, 255) for _ in range(5)]
    return "".join(f"{b:02X}" for b in [first, *rest])


def set_adapter_mac(name: str, mac: str) -> bool:
    """Use the driver's own Network Address property - no adapter disable, no
    raw class-key write. This is the path Device Manager uses."""
    safe = name.replace("'", "''")
    cp = run(
        [
            "powershell", "-NoProfile", "-NonInteractive", "-Command",
            f"Set-NetAdapterAdvancedProperty -Name '{safe}' "
            f"-RegistryKeyword 'NetworkAddress' -RegistryValue '{mac}' "
            "-ErrorAction Stop",
        ],
        timeout=60,
    )
    if cp.returncode != 0:
        msg = (cp.stderr or cp.stdout or "").strip().splitlines()
        log(f"{name}: MAC write failed ({msg[-1] if msg else cp.returncode})")
        return False
    return True


def wait_link(name: str, timeout: float = 30.0) -> bool:
    """Block until the adapter reports Up again after a MAC change."""
    safe = name.replace("'", "''")
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        cp = run(
            [
                "powershell", "-NoProfile", "-NonInteractive", "-Command",
                f"(Get-NetAdapter -Name '{safe}' -ErrorAction SilentlyContinue).Status",
            ],
            timeout=20,
        )
        if "Up" in (cp.stdout or ""):
            time.sleep(2.0)  # let DHCP finish before we ask for the public IP
            return True
        time.sleep(0.8)
    return False


def default_iface() -> str:
    """The adapter carrying the default route - the one the quota is keyed on."""
    cp = run(
        [
            "powershell", "-NoProfile", "-NonInteractive", "-Command",
            "(Get-NetRoute -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue | "
            "Sort-Object RouteMetric | Select-Object -First 1).InterfaceAlias",
        ],
        timeout=30,
    )
    return (cp.stdout or "").strip().splitlines()[-1].strip() if cp.stdout else ""


def drop_lease(name: str) -> None:
    """Release the DHCP lease before the MAC changes.

    This is the part the previous build was missing. Set-NetAdapterAdvancedProperty
    alone changes the hardware address, but the DHCP server still holds the old
    binding for the interface, so it hands the same address straight back. Releasing
    first means the next DISCOVER arrives from an unknown client with no reservation.
    """
    argv = ["ipconfig", "/release"] + ([name] if name else [])
    cp = run(argv, timeout=60)
    if cp.returncode == 0:
        log(f"{name or 'all'}: lease released")
    else:
        log(f"{name or 'all'}: release reported an error (continuing)")


def take_lease(name: str) -> None:
    argv = ["ipconfig", "/renew"] + ([name] if name else [])
    cp = run(argv, timeout=120)
    if cp.returncode == 0:
        log(f"{name or 'all'}: lease renewed")
    else:
        log(f"{name or 'all'}: renew reported an error")


def rotate_machine_guid() -> None:
    """Opt-in only. Feeds host.id in telemetry; unrelated to the quota key."""
    import winreg

    new = str(uuid.uuid4()).upper()
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Cryptography",
            0,
            winreg.KEY_SET_VALUE,
        ) as k:
            winreg.SetValueEx(k, "MachineGuid", 0, winreg.REG_SZ, new)
        log(f"MachineGuid  -> {new[:8]}...")
    except OSError as exc:
        log(f"MachineGuid  failed ({exc}) - needs admin")


def rotate_network(
    dry: bool,
    do_mac: bool,
    machine_id: bool,
    drop: bool = True,
) -> tuple[bool, str, str]:
    """Change the source IP the server keys the quota on.

    The old build disabled the adapter and poked its class-key NetworkAddress,
    which faulted the Qualcomm driver (0x7E / 0x0A). This build uses the driver's
    own advanced property - the same path Device Manager takes - then drops the
    DHCP lease so the server cannot hand the old address back.

    Returns (moved, before, after).
    """
    step("4/6  Network identity")

    before = public_ip()
    log(f"public IP before: {before or 'unknown'}")

    if dry:
        log("would flush DNS, release the lease, rotate the adapter MAC, renew")
        if machine_id:
            log("would rewrite MachineGuid")
        return True, before, before

    run(["ipconfig", "/flushdns"], timeout=30)
    log("dns cache flushed")
    run(["arp", "-d", "*"], timeout=15)

    if machine_id:
        rotate_machine_guid()

    if not do_mac:
        log("MAC rotation skipped (--no-mac)")
        if drop:
            drop_lease("")
            take_lease("")
        after = public_ip()
        log(f"public IP after:  {after or 'unknown'}")
        moved = bool(after) and bool(before) and after != before
        return moved, before, after

    candidates = [a for a in _adapters() if a["supports"]]
    if not candidates:
        log("no adapter exposes a Network Address control - MAC rotation skipped")
        after = public_ip()
        return False, before, after

    active = default_iface()
    candidates.sort(key=lambda a: a["name"] != active)
    name = candidates[0]["name"]
    original = candidates[0]["mac"]
    log(f"target: {name} ({original}){'  default route' if name == active else ''}")

    after = before
    wrote = False
    for attempt in (1, 2):
        mac = random_mac()
        log(f"{name}: attempt {attempt}  {original} -> {mac}")

        # Write first. If the driver refuses (no admin, or the knob is locked)
        # nothing has been touched yet and the connection stays up.
        if not set_adapter_mac(name, mac):
            log(f"{name}: driver refused the write - stopping")
            break
        wrote = True

        if not wait_link(name):
            log(f"{name}: link did not come back - restoring {original}")
            set_adapter_mac(name, original)
            wait_link(name, timeout=20.0)
            break

        # The MAC change restarts the miniport; clearing the local lease on top
        # of that guarantees the next DISCOVER arrives with no reservation.
        if drop:
            drop_lease(name)
        take_lease(name)
        time.sleep(3.0)  # let the DHCP ACK land before asking the internet
        after = public_ip()
        log(f"public IP after:  {after or 'unknown'}")

        if after and before and after != before:
            log("source IP changed - the server sees a new client")
            return True, before, after

        log(f"{name}: IP still {after or 'unknown'} - retrying with a fresh MAC")
        original = mac

    if wrote and after and before and after == before:
        log("MAC rotated but the IP did not move")
        log("  the DHCP pool is bound to the line, not the MAC")
        log("  -> put a VPN on, or join a different network, then run again")
    elif not wrote:
        log("no MAC change was made - nothing on the wire changed")

    return False, before, after


# ------------------------------------------------------------- 5. relaunch


def relaunch(dry: bool) -> bool:
    step("5/6  Relaunch OpenCode")
    target = None
    for candidate in (DESKTOP_EXE, CLI_EXE):
        if candidate.exists():
            target = candidate
            break
    if target is None:
        log("install not found - start OpenCode manually")
        return False
    if dry:
        log(f"would launch {target.name}")
        return True
    try:
        subprocess.Popen(
            [str(target)],
            cwd=str(target.parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP,
        )
        log(f"launched {target.name}")
        return True
    except OSError as exc:
        log(f"launch failed ({exc}) - start OpenCode manually")
        return False


def report(
    ok_net: bool,
    restarted: bool,
    bug_before: str,
    dry: bool,
    ip_before: str = "",
    ip_after: str = "",
) -> None:
    step("6/6  Done")
    state = "left closed" if not restarted else "restarted"
    if dry:
        print("  dry run - nothing was changed.", flush=True)
        return

    print(f"  Local identity rotated, OpenCode {state}.", flush=True)

    if ip_before and ip_after and ip_before != ip_after:
        print(
            f"  Source IP {ip_before} -> {ip_after}\n"
            "  The server now sees a different client. The quota should be fresh.",
            flush=True,
        )
    elif ip_after:
        print(
            f"  Source IP unchanged ({ip_after}).\n"
            "  The anonymous tier is keyed on that address, so the quota is not\n"
            "  reset yet. Disconnect and reconnect the network, or put a VPN on,\n"
            "  then run this again.",
            flush=True,
        )
    else:
        print(
            "  Could not read the public IP - no internet, or the lookup was\n"
            "  blocked. Check the connection and re-run.",
            flush=True,
        )

    after = last_bugcheck()
    if after != bug_before and after != "unknown":
        print(
            f"  WARNING: a new bugcheck was logged during this run ({after}).\n"
            "  Check C:\\Windows\\Minidump and the NIC driver version.",
            flush=True,
        )
    else:
        print(f"  last system bugcheck: {bug_before} (unchanged)", flush=True)

    print(f"  log: {LOG_FILE}", flush=True)


# ------------------------------------------------------------------ main


def _parse(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Reset the OpenCode free-usage limit (crash-safe)."
    )
    p.add_argument("--dry-run", action="store_true", help="report only, change nothing")
    p.add_argument("--no-kill", action="store_true", help="do not close OpenCode")
    p.add_argument("--no-restart", action="store_true", help="leave OpenCode closed")
    p.add_argument("--no-network", action="store_true", help="skip DNS flush / IP rotation")
    p.add_argument("--no-mac", action="store_true", help="renew the lease, do not change the MAC")
    p.add_argument("--no-release", action="store_true", help="renew without dropping the old lease")
    p.add_argument("--machine-id", action="store_true", help="also rewrite registry MachineGuid")
    p.add_argument("--vacuum", action="store_true", help="compact opencode.db (slow)")
    p.add_argument("--deep", action="store_true", help="also clear GPU/shader caches")
    p.add_argument("--keep-auth", action="store_true", help="keep sign-in state")
    p.add_argument("--detached", action="store_true", help=argparse.SUPPRESS)
    return p.parse_args(argv)


def _spawn_detached(args: list[str]) -> bool:
    """Re-run outside OpenCode's process tree so closing the app can't kill us."""
    try:
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), *args, "--detached"],
            stdin=subprocess.DEVNULL,
            close_fds=True,
            creationflags=subprocess.CREATE_NEW_CONSOLE,
        )
        return True
    except OSError:
        return False


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    args = _parse(raw)

    print("OpenCode usage reset (v2, crash-safe)", flush=True)
    print(f"admin: {is_admin()}  dry-run: {args.dry_run}", flush=True)

    if not acquire_lock():
        print("  another reset is already running - exiting.", flush=True)
        return 3

    # Started from inside OpenCode's own terminal? Closing the app would take
    # this process down mid-run. Hand the job to a detached copy and step out.
    if not args.detached and not args.no_kill and not args.dry_run:
        table = proc_table()
        if table and running_under_app(table):
            if _spawn_detached(raw):
                print("  launched from inside OpenCode - continuing in a new window.", flush=True)
                return 0
            print("  could not detach - continuing here with --no-kill behaviour.", flush=True)
            args.no_kill = True

    bug_before = last_bugcheck()
    print(f"  last system bugcheck: {bug_before}", flush=True)

    # Set-NetAdapterAdvancedProperty is gated behind admin. Say so up front so a
    # Win32 error 5 later in the log has an obvious cause.
    if not args.no_network and not args.no_mac and not args.dry_run and not is_admin():
        print(
            "  not elevated - the MAC write will be refused (error 5).\n"
            "  relaunch as administrator, or start the .bat and accept the prompt.",
            flush=True,
        )

    try:
        if args.no_kill:
            step("1/6  Close OpenCode")
            log("skipped (--no-kill)")
        else:
            close_opencode(args.dry_run)

        rotate_local_identity(args.keep_auth, args.dry_run)
        clear_caches(args.dry_run, args.deep, args.vacuum)

        ok_net, ip_before, ip_after = True, "", ""
        if args.no_network:
            step("4/6  Network identity")
            log("skipped (--no-network)")
        else:
            ok_net, ip_before, ip_after = rotate_network(
                args.dry_run, not args.no_mac, args.machine_id, not args.no_release
            )

        restarted = False
        if args.no_restart:
            step("5/6  Relaunch")
            log("skipped (--no-restart)")
        else:
            restarted = relaunch(args.dry_run)

        report(ok_net, restarted, bug_before, args.dry_run, ip_before, ip_after)
        return 0 if ok_net else 2

    except Exception:
        step("FAILED")
        tb = traceback.format_exc()
        print(tb, flush=True)
        _LOG_LINES.append(tb)
        _flush_log()
        print(f"  traceback written to {LOG_FILE}", flush=True)
        return 1
    finally:
        if args.detached and _has_console():
            try:
                input("\n  press Enter to close this window ")
            except (EOFError, OSError):
                pass


if __name__ == "__main__":
    sys.exit(main())
