# Proposal: chrome-profile

## Why

The owner reported on 2026-12-05: on the test machines (the Windows 11 test PC, the Windows VM, the Mac mini) the
right Google account often cannot sign in, because the Chrome window that happens to be open belongs to another
profile. Agents then sign in and out in random Chrome windows. Claude Desktop's own sign-in opens in the last active
Chrome window, so with several profiles open it lands in whichever one was used last. A project's run on the test PC
failed the same day on a `focus` of Claude's sign-in page in Chrome.

Measured the same day: on those machines each profile's Chrome sign-in (`Local State` → `profile.info_cache` →
`user_name`) names at most one account, a profile signed in only on the web has none there but lists it in its own
`Preferences` → `account_info`, one machine has two profiles signed in to the same account, and a Windows window
title does not carry the profile's name.

## What changes

- `desktape.py chrome --account EMAIL [--url URL] [--only]` opens a new Chrome window in that account's profile on
  the target, in the desktop session, and brings it to the front, so it is the last active Chrome window.
- The profile comes from the target's `chrome_profiles: {email: profile folder}` in the targets file, else from the
  one profile whose Chrome sign-in, then whose web sign-in, is that account; none or several stop the command with
  the profiles listed. `--profile DIR` names it directly.
- `--only` closes the target's other Chrome windows (minimises them on a `tidy: minimize` machine), then brings the
  new one back to the front.
- `desktape.py chrome --list` prints each profile: folder, name, Chrome sign-in, web sign-ins, mapped accounts.
- The skill and `knowledge/<os>.md` say: open the account's profile before any Google or Claude sign-in.

## Impact

`desktape.py` (targets file field, `cmd_chrome`, the selftest), `targets.example.yaml`, `skills/desktape/SKILL.md`,
`knowledge/windows.md`, `knowledge/macos.md`, `docs/MEASURED.md`, `docs/user-guide.md`, the CHANGELOG.
