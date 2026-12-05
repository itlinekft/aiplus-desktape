# Tasks: linux-target

- [x] 1.1 `os: linux` in profiles and from `uname -s`; `Target` POSIX paths for Linux (home, mkdir, size, ffmpeg) [REQ: a-linux-target-uses-the-same-driver-and-allowlist]
- [x] 1.2 The Linux driver connection: session environment prelude, profile overrides, `cua-driver serve` autostart [REQ: a-linux-target-uses-the-same-driver-and-allowlist]
- [x] 1.3 `linux_line` / `linux_element`: the AT-SPI tree in the Windows vocabulary; selftest with the measured lines [REQ: a-linux-tree-reads-like-a-windows-tree]
- [x] 1.4 `machine:` in profiles as the `BoxLock` key; selftest: a booking through one target blocks the other [REQ: targets-that-are-one-machine-share-one-lock]
- [x] 1.5 Measure on a Linux X11 target: `look`, one `act` (a key), a short `record`, the shared booking; write `docs/MEASURED.md` (a click by element, typing and a tape run are not measured yet) [REQ: a-linux-target-uses-the-same-driver-and-allowlist]
- [x] 1.7 Never claim a screen reader: `CUA_DRIVER_RS_A11Y_ADVERTISE_MODE=is_enabled_only` and the session's `XDG_CURRENT_DESKTOP` in the driver's environment; selftest [REQ: a-linux-target-uses-the-same-driver-and-allowlist]
- [x] 1.6 `targets.example.yaml`, `docs/setup-target.md` Linux section, README, CHANGELOG [REQ: a-linux-target-uses-the-same-driver-and-allowlist]
