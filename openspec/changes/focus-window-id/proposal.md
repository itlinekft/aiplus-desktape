# Proposal — focus-window-id

## Why

Measured 2026-12-01 on a Windows 11 test PC (a peer project's live round): three Chrome profiles were open, all titled
`AI+ CRM - Google Chrome`. `focus`, `look --window` and `act --window` pick the first window with that title, so the
session raised the window and checked the profile button before every act, and one act still landed on another
window of the same title. Nothing in desktape names which of several same-titled windows it took, and nothing lets
a caller pick one.

Measured 2026-11-30 on the same machine: `look --map <file>` whose `window:` is a selector dict
(`{title: " - Google Chrome", suffix: true}`) crashed with a TypeError where `look` builds its state file name from the
title; `focus` takes the dict, `look` does not. `--window` on the command line only takes an exact title, and a
claude.ai tab's title changes when the chat is named.

The same round needed `desktape unlock` twice: the session had taken over its own project's earlier, dead lease, and
the first unlock handed the lock back to that lease (panel-polish D3) instead of freeing it.

## What changes

- `focus` takes `window_id`: `{window_id: 1234}` alone, or with `title` (exact, `prefix` or `suffix`), which must then
  also fit. A window id that no longer exists, or whose title does not fit, fails the step and names the window's
  real title.
- When several windows fit the title and no `window_id` is given, the first is still taken (no tape changes
  meaning), but `look` prints the window it read (`window <id>, pid <pid>`) and one line listing the other windows
  of that title with their ids; `focus` logs the same as a warning.
- `--window` of `look`, `act` and `wait` takes a YAML flow mapping (`--window '{title: X, window_id: 1234}'`), the
  same selector a tape's `focus` and a map's `window:` take. `look` works with a dict `window:` in the map.
- `unlock` frees the lock in one call when the lease it would hand back belongs to the same label (the project's own
  earlier session, whose process is gone).

## Impact

`desktape.py` (`Runner.focus`, `look`, `wait_poll`, the argument parsing, `BoxLock.unlock`), the selftest, the
README's `look`/`act` section, the CHANGELOG. No new driver tool; nothing on the `ALLOWED` list changes.
Not done: matching a second string inside the window (the profile button). A window id read from `look` is enough
for a caller, and a tree match before focusing would cost a full read of every same-titled window.
