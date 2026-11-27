# OpenCode Killer

A purple glassmorphism console that resets the OpenCode free-usage limit on
Windows by changing the address the server keys the quota on.

```
OpenCode Killer.bat     launcher
OpenCode Killer.ps1     the window
reset_usage.py          the engine
```

Double-click **`OpenCode Killer.bat`** and accept the UAC prompt. That's the
whole install.

---

## Why the quota comes back

The "Free usage limit reached" banner is issued by the hosted OpenCode Console,
not by anything stored on disk. With no `auth.json` you are on the anonymous
tier: the API key is forced to the literal string `public`, no device id or
hardware fingerprint is sent, and the only durable identity left on the wire is
your source IP.

So a reset that actually works has to change **the IP the server sees**. Deleting
local files does not do that on its own.

This build does it in the order that works:

1. **Rotate the adapter MAC** through the driver's own `Network Address`
   property — the same control Device Manager exposes.
2. **Drop the DHCP lease** so the server has no reservation to hand back.
3. **Renew**, which sends a fresh DISCOVER from an unknown client.
4. **Verify** the public IP actually moved, and retry once with a second MAC if
   it didn't.

Step 2 is what the previous build was missing. `Set-NetAdapterAdvancedProperty`
alone changes the hardware address, but the DHCP server still holds the old
binding for the interface and hands the same address straight back. Releasing
first is the difference between "MAC changed" and "IP changed".

If the pool is bound to the line rather than the MAC, no amount of local work
will move the IP. In that case the tool says so plainly and you use a VPN or a
different network.

---

## The window

```
OPENCODE KILLER                                  github.com/marcelafsar
usage reset console  /  glass build

ACTIONS
  FULL CLEAR     close  +  wipe identity and caches  +  MAC rotate  +  relaunch
  CLEAR ONLY     close  +  wipe, leave OpenCode closed
  CACHES ONLY    no identity reset, no network touch

READY                                          pick an option
  live log
                                                        EXIT
```

- **FULL CLEAR** — closes OpenCode, rotates `MachineGuid`, purges the kv cache,
  clears Electron caches, flushes DNS, rotates the MAC, drops and renews the
  lease, relaunches.
- **CLEAR ONLY** — same wipe, but leaves the app closed.
- **CACHES ONLY** — cache purge with no identity or network touch.
- **EXIT** / the `✕` / `Esc` — close the window.

Status runs `CLEARING ...` → `CLEARED` → back to `READY`, so the same window
stays open for the next run. If the engine ran but the IP did not move, the
status reads `CLEARED - IP UNCHANGED` in amber and the log says why.

The GitHub pill in the header opens <https://github.com/marcelafsar>.

---

## Elevation

`Set-NetAdapterAdvancedProperty` is gated behind admin. Without it Windows
returns `Win32 error 5` and the MAC write silently does nothing.

The window therefore re-launches itself elevated once at startup. One UAC prompt,
then the MAC path works. Decline it and the tool still clears caches and flushes
DNS — it just cannot change the IP, and the log says so before it starts.

For UI work only, `-NoElevate` skips the self-elevation:

```powershell
powershell -ExecutionPolicy Bypass -File "OpenCode Killer.ps1" -NoElevate
```

---

## What the engine touches

| Path | Action |
|---|---|
| `%APPDATA%\ai.opencode.desktop\.updaterId` | new UUID |
| `%APPDATA%\ai.opencode.desktop\Local State` | `installation_date2` reset |
| `%APPDATA%\ai.opencode.desktop\{Cache, Code Cache, GPUCache, ...}` | removed |
| `~\.local\share\opencode\auth.json` | backed up, then removed |
| `~\.local\share\opencode\log\*` | removed |
| `~\.local\share\opencode\opencode.db` | cached kv rows deleted |
| `HKLM\SOFTWARE\Microsoft\Cryptography\MachineGuid` | new UUID (FULL CLEAR only) |
| NIC `NetworkAddress` advanced property | new locally-administered MAC |
| DHCP lease | released, then renewed |
| DNS resolver cache | flushed |

Nothing else. No adapter disable, no class-key registry write, no driver install.

---

## Why there is no kernel driver

There was never a kernel build that worked — the kernel-shaped build was the one
that disabled the adapter and wrote `NetworkAddress` into the NIC's class key,
and that is what produced:

```
0x7E  SYSTEM_THREAD_EXCEPTION_NOT_HANDLED
0x0A  IRQL_NOT_LESS_OR_EQUAL
```

on a Qualcomm FastConnect 7800. Bringing that back would bring the bugchecks
back with it.

A filter driver cannot replace it either: the MAC that goes out on the wire is
programmed by the **miniport**, from its own `NetworkAddress` value. A filter
only sees the packets after the hardware has already stamped them. The only
kernel-side operation that would matter is the same class-key write that faulted
the driver.

The privilege problem that made the kernel path look necessary is solved by the
single UAC prompt. The functional problem — the server handing the old lease
back — is solved by the release step. Neither needs ring 0.

---

## Engine flags

The window covers the normal cases. The engine is a plain CLI if you want it
directly:

```
python reset_usage.py                full reset + relaunch
python reset_usage.py --dry-run      report only, change nothing
python reset_usage.py --no-kill      do not close OpenCode
python reset_usage.py --no-restart   do not relaunch OpenCode
python reset_usage.py --no-network   skip DNS flush / MAC / lease
python reset_usage.py --no-mac       renew the lease, leave the MAC alone
python reset_usage.py --no-release   renew without dropping the old lease
python reset_usage.py --machine-id   also rewrite registry MachineGuid
python reset_usage.py --vacuum       compact opencode.db (slow, optional)
python reset_usage.py --deep         also clear GPU / shader caches
python reset_usage.py --keep-auth    do not touch sign-in state
```

Exit codes: `0` cleared and IP moved, `2` cleared but IP unchanged, `3` another
run already holds the lock, `1` unexpected error.

---

## Troubleshooting

- **`CLEARED - IP UNCHANGED`** — the MAC changed but the DHCP pool gave the same
  address back. The pool is bound to your line, not the MAC. Use a VPN, or join a
  different network, then run it again.
- **`MAC write failed (Windows System Error 5)`** — the window is not elevated.
  Close it and start `OpenCode Killer.bat` again, accepting the UAC prompt.
- **Banner still there after a clear** — the edge caches the old IP for a few
  minutes. Give it five.
- **`python was not found`** — install Python and tick *Add Python to PATH*.
- **`opencode.db skipped`** — the app still had the file open. Use FULL CLEAR,
  which closes it first.
- **Window won't appear** — run the `.ps1` from a PowerShell prompt to see the
  error, or check `%TEMP%\killer_compose_err.txt`.
- **Every run is logged** to `%TEMP%\opencode_reset.log`.

---

Made by [marcelafsar](https://github.com/marcelafsar).
