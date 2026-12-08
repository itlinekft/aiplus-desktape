# Proposal — linux-target

## Why

The owner wants desktape to drive a Linux desktop too ("desktape kezelje … linux UI felületét is"): the first one
is the Linux host of a test VM, booted into a recorder mode with a GNOME session on X11. Today agents drive it by
hand over SSH. desktape refuses a Linux host outright, and the README lists Linux as a roadmap item.

Measured on 2026-12-05 (Ubuntu 22.04, GNOME on X11, `docs/MEASURED.md`): Cua Driver publishes a Linux x86_64
build of the pinned 0.55.0 release. It runs as the user with no package install, its `doctor` finds the X11
display and the AT-SPI bus, and it serves the same MCP tools under the same names as on Windows and macOS. Its
tree uses AT-SPI role names (`push button`, `entry`, `page tab`), which desktape's tree parser does not read.

The VM and its host are one physical machine: while the host runs the recorder mode, the Windows VM is down. Two
targets that are one machine must not be booked as if they were two.

## What Changes

- **`os: linux`** in a target profile; a host whose `uname -s` says `Linux` is a Linux target instead of an error.
- **The Linux backend:** `~/.local/bin/cua-driver mcp` over SSH, with the logged-in desktop session's `DISPLAY`,
  `XAUTHORITY` and `DBUS_SESSION_BUS_ADDRESS` taken from that session's own process (a profile may name them). A
  missing daemon is started with `cua-driver serve` in that environment. Files, home, sizes and ffmpeg through
  POSIX shell commands.
- **A Linux tree reads like a Windows tree:** AT-SPI role names mapped to the Windows vocabulary (`push button`
  → `Button`, `entry` → `Edit`, `frame`/`dialog` → `Window`, …), the description as the label when there is
  none, `value="…"` into the brackets, the driver's trailing hints dropped, U+FFFC placeholders removed from
  labels, and `showContextMenu`/`clickAncestor` not counted as actions.
- **`machine:` in a target profile:** targets with the same `machine:` share one lock and one booking list, so
  a booking of one keeps the other out too.
- **Docs:** `docs/setup-target.md` Linux section, `docs/MEASURED.md`, README and `targets.example.yaml`.

Out of scope for this change: Wayland sessions, OCR on Linux, `tidy` rules for Linux desktop shells, the
captioned video's caption burn on Linux, and a Linux setup script.

## Capabilities

### New Capabilities

None: Linux is a third target OS of the existing `tape-runner`.

### Modified Capabilities

- `tape-runner`: a target may be Linux; targets may share one machine's lock and bookings.

## Impact

`desktape.py` (target OS, `Target`, `Cua`, `BoxLock`, profile loading, tree rewrite, selftest),
`targets.example.yaml`, `docs/setup-target.md`, `docs/MEASURED.md`, `README.md`, `CHANGELOG.md`.
