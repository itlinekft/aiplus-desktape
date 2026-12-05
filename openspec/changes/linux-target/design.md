# Design — linux-target

## D1. The pinned Cua Driver's Linux build, not a desktape-made driver

Cua Driver 0.55.0 ships `cua-driver-rs-0.55.0-linux-x86_64-binary.tar.gz` (SHA-256 in the release's
`checksums.txt`). It is one user-local binary needing only libX11, libXi and libxkbcommon, which a GNOME desktop
has. It reads AT-SPI, clicks by element token, sends keys, and records. Writing an X11/AT-SPI driver in desktape
would duplicate it (project rule: reuse drivers). desktape keeps its allowlist: the same `ALLOWED` tools.

Installed at `~/.local/bin/cua-driver`, the path the macOS backend already uses.

## D2. The desktop session's environment comes from the session itself

An SSH session has no `DISPLAY`. The driver needs the logged-in session's `DISPLAY`, `XAUTHORITY` and
`DBUS_SESSION_BUS_ADDRESS` (measured: `:1`, `/run/user/1000/gdm/Xauthority`, `unix:path=/run/user/1000/bus` on
GNOME/X11 with GDM). Those differ per display manager and per boot, so desktape does not hard-code them: one
POSIX shell prelude reads them from `/proc/<pid>/environ` of the user's newest `gnome-shell` (else the newest of
the user's processes that has a `DISPLAY`) and exports them. A profile's `display:`, `xauthority:` and
`dbus:` keys override what is found.

The daemon (`cua-driver serve`) is started with `setsid -f` in that environment, its output in
`~/.cache/cua-driver/serve.log`. `cua-driver mcp` then connects to it.

## D3. AT-SPI trees in the Windows vocabulary

Like macOS (macos-target D3), the core keeps one vocabulary. Measured line shapes (Chrome, GNOME Terminal):

```
- [13] push button "Back" (description "Press to go back, …") [enabled=false actions=[doDefault,showContextMenu]]
- [14] scroll bar "" value="0.0" [actions=[]] (unlabelled scroll bar; 1st of 1 scroll bar in this window)
- [6] menu "File" [actions=[click]] (closed menu, 5 items; click it to open)
- label = "✳ Claude Code"
```

`linux_line` rewrites a line to `- [i] Role "label" [value="…" enabled=false actions=[…]]`: the role through
`LINUX_ROLES` (unknown ones CamelCased: `image map` → `ImageMap`), U+FFFC removed from the label, the
description used when the label is empty, `= "…"` and `value="…"` moved into the brackets, the trailing
parenthesised hint dropped, `showContextMenu` and `clickAncestor` dropped from the actions. Structured elements get
the same role and label. A container (`panel`, `section`, `filler`) whose only action is `doDefault` keeps no
actions, so Chrome's hundreds of panels are not printed as elements.

## D4. One machine, one lock

`machine: <name>` in a profile is the key of the target's lock file, bookings and queue (`BoxLock`), in place of
the host string. Two profiles with the same `machine:` therefore see one holder, one lease and one booking list;
a booking made through either keeps the other out. A profile without `machine:` keeps its host string as the
key, so existing lock files and bookings stay where they are.

## D5. Never claim a screen reader

On start the driver tells the session that an assistive technology runs, so toolkits publish their trees. Its
default depends on `XDG_CURRENT_DESKTOP`: on GNOME only `IsEnabled`; with no desktop name it also sets
`ScreenReaderEnabled`, and GNOME then starts Orca. Measured 2026-12-05: the first prelude did not pass
`XDG_CURRENT_DESKTOP`, Orca started and spoke aloud in a recording studio. desktape therefore always passes
`CUA_DRIVER_RS_A11Y_ADVERTISE_MODE=is_enabled_only` (and the session's `XDG_CURRENT_DESKTOP`), on every desktop.

## Risks

- A tree from a toolkit without accessibility (Tk) is empty: `look` shows the window and nothing else; the
  screen picture is still available (`get_desktop_state`).
- The driver's X11 input goes to the real display; on a machine a person uses, the profile's `use: personal`
  rules apply as elsewhere.
