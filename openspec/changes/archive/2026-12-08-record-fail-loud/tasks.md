# Tasks — record-fail-loud

- [x] 1.1 `Cua.call` audits a call that fails on a closed connection; `Cua.close` tolerates a closed pipe; `Cua.alive` and `Cua.revive` (new connection, daemon autostart) [REQ: a-lost-take-is-reported-never-silent]
- [x] 1.2 `Segments.tick` ends the segment on a lost connection, revives and starts the next; a file under the minimum size counts as no video [REQ: a-lost-take-is-reported-never-silent]
- [x] 1.3 `cmd_record` writes `summary.json` with `ok` and the reason on every exit, prints `record FAILED:`, alerts, exits 1 [REQ: a-lost-take-is-reported-never-silent]
- [x] 1.4 Windows memory preflight at the start of `record`: free commit and the daemon's commit, logged, in the summary, warned under a threshold [REQ: a-lost-take-is-reported-never-silent]
- [x] 1.5 Selftest: a driver that dies after `start_recording` (closed connection, 48-byte file) and one that cannot be revived [REQ: a-lost-take-is-reported-never-silent]
- [x] 1.6 `knowledge/windows.md` (the measured memory trap), `docs/tape-format.md` (summary fields), CHANGELOG [REQ: a-lost-take-is-reported-never-silent]

- [x] 2.1 `Segments.unreadable` probes every segment with the target's ffmpeg in one shell call; `join` leaves out a segment it cannot open, `gaps`, `recorded` and the summary say so [REQ: an-unreadable-segment-never-costs-the-good-ones]
- [x] 2.2 `record`: a failed join or download brings each segment's file into the run folder (`segment_files`); the target's folder goes only when all came, else `kept_on_target`; an unreadable segment is downloaded on success too, also in a video run that does not redact [REQ: an-unreadable-segment-never-costs-the-good-ones]
- [x] 2.3 Selftest (an unreadable first segment; a failed join; a failed download), the probe measured on a Windows 11 test PC, `docs/tape-format.md`, `knowledge/windows.md`, `docs/MEASURED.md`, CHANGELOG [REQ: an-unreadable-segment-never-costs-the-good-ones]
