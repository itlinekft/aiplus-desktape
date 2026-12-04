# Proposal: win-hotkey-guard

## Why

Reported on 2026-12-04 from the Windows 11 test PC: `act '{hotkey: [win, r]}' '{type: …}' '{key: enter}'` did not
reach the Run dialog. The dialog opened late and behind, so the text went into the window in front, Claude Desktop,
and was sent there as a chat message. Input that cannot reach the shell has to fail closed. The same project could
not `look` at the target's Chrome: `--window` takes only an exact title, and a browser title carries the page's own
title in front. While measuring the way to open a URL there, `check_value`'s address-bar form failed on a site's
root, which Chrome's bar shows without its `/`.

## What changes

- A `type` or `key` step right after a `hotkey` with the Win key (the window-arranging arrows aside) is refused
  before any tool call, unless it says `into:` or a `focus` step comes between them.
- `look --window` takes, besides a title, the `focus` step's dict form as JSON (`{title, prefix|suffix, app}`).
- `check_value {address_bar: true}` counts a bare host in the bar as the host and `/`.

## Impact

`desktape.py` (`shell_hotkey`, `check_selectors`, `look`, `address_matches`), the selftest, `docs/tape-format.md`,
`knowledge/windows.md`, `docs/MEASURED.md`, the CHANGELOG.
