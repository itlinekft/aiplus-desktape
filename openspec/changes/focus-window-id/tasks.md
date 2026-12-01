# Tasks — focus-window-id

- [x] 1.1 `Runner.focus`: `window_id` alone or with a title; errors name the id and the real title [REQ: focus-one-of-several-windows-by-its-id]
- [x] 1.2 Several windows fit: warning with the others' ids; `look` prints the window read and the others [REQ: focus-one-of-several-windows-by-its-id]
- [x] 1.3 `--window` takes a YAML flow mapping for `look`, `act` and `wait`; `look` works with a dict map `window:` [REQ: a-window-selector-on-the-command-line]
- [x] 1.4 `BoxLock.unlock`: a took_from of the same label is dropped, not handed back [REQ: unlock-frees-the-project-s-own-stale-lease-in-one-call]
- [x] 1.5 Selftest for each scenario; README `look`/`act` section; CHANGELOG
- [ ] 1.6 Measure on a Windows test PC with two same-titled windows (look lists both ids, act with window_id hits the right one) into `docs/MEASURED.md`
