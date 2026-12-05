# Spec Delta — tape-runner

## ADDED Requirements

### Requirement: A Linux target uses the same driver and allowlist

A target profile SHALL accept `os: linux`, and a host whose `uname -s` answers `Linux` SHALL be a Linux target.
On it desktape SHALL connect to `~/.local/bin/cua-driver mcp` over SSH, with the logged-in desktop session's
`DISPLAY`, `XAUTHORITY` and `DBUS_SESSION_BUS_ADDRESS` (read from that session's process unless the profile
names them) and with telemetry, the update check and the script runner switched off. It SHALL start a missing
daemon with `cua-driver serve` in that environment, and SHALL call only the tools on `ALLOWED`.

#### Scenario: an X11 desktop over SSH

- **WHEN** `desktape.py --target box-linux look --window "New Tab - Google Chrome"` runs and the profile says
  `os: linux`
- **THEN** desktape connects to the driver in the logged-in session and prints the window's elements

#### Scenario: no screen reader

- **WHEN** desktape starts or connects to the driver on a Linux target
- **THEN** the driver's environment holds `CUA_DRIVER_RS_A11Y_ADVERTISE_MODE=is_enabled_only`, so the session's
  screen reader is never switched on

#### Scenario: no daemon after a reboot

- **WHEN** no `cua-driver serve` runs on the Linux target
- **THEN** desktape starts it in the desktop session's environment, logs a warning, and connects once more

### Requirement: A Linux tree reads like a Windows tree

On Linux, desktape SHALL map AT-SPI role names to the Windows vocabulary, SHALL take an element's description
as its label when it has no label, SHALL remove U+FFFC from labels, SHALL read `= "…"` and `value="…"` as the
element's value, SHALL drop the driver's trailing hint, and SHALL NOT count `showContextMenu` or `clickAncestor`
as actions.

#### Scenario: a Chrome button

- **WHEN** the driver reports `- [15] push button "Reload" (description "Reload this page") [actions=[press,showContextMenu]]`
- **THEN** `look` prints `Button "Reload" (press)`, and `click: {label: Reload, role: Button}` clicks it

### Requirement: Targets that are one machine share one lock

A target profile SHALL accept `machine: <name>`. Targets with the same `machine:` SHALL share one lock, one
lease, one booking list and one queue, so a booking or a running command through one keeps the other out.

#### Scenario: a VM and its host

- **WHEN** a project books `box-vm` (with `machine: box`) and another project runs `look` on `box-host` (with
  `machine: box`) inside that booking
- **THEN** the `look` is refused as for a booked target, naming the booking
