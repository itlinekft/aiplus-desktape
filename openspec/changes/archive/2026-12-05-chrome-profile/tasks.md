# Tasks: chrome-profile

- [x] 1.1 Targets file: `chrome_profiles:` (account → profile folder), validated; `targets.example.yaml` [REQ: chrome-opens-in-the-account-s-own-profile]
- [x] 1.2 Profile lookup in the D1 order from `Local State` and `Preferences`, folder-name check; selftest [REQ: chrome-opens-in-the-account-s-own-profile]
- [x] 1.3 `chrome --account [--url] [--profile]`: start in the desktop session, new window by diff, front; selftest [REQ: chrome-opens-in-the-account-s-own-profile]
- [x] 1.4 `--only`: close or minimise the other Chrome windows, the new one back in front; selftest [REQ: only-the-account-s-window-stays]
- [x] 1.5 `chrome --list` [REQ: the-target-s-chrome-profiles-are-listed]
- [x] 1.6 Measure on the Windows 11 test PC, the Windows VM and the Mac mini; `docs/MEASURED.md`, `knowledge/windows.md`, `knowledge/macos.md`, `skills/desktape/SKILL.md`, `docs/user-guide.md`, CHANGELOG [REQ: chrome-opens-in-the-account-s-own-profile]
