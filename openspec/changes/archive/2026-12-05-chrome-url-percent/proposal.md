# Proposal: chrome-url-percent

## Why

`desktape chrome --url` refuses every `%` on every operating system, so a percent-encoded address (a search for
`from:x` is `from%3Ax`) cannot be opened at all, and on macOS the refusal is not even needed: the address is passed
through `sh` single-quoted. On Windows the command line goes through cmd twice (the SSH command and the scheduled
task), and cmd replaces `%NAME%` only when NAME is a defined variable (measured on the Windows 11 test VM,
2026-12-05: `a%3Ab%3Ac%2Fd` stays as it is at both levels, `x%OS%y` becomes `xWindows_NTy`).

## What changes

- macOS: `--url` takes any http(s) address without whitespace; it is single-quoted for `sh`.
- Windows: `%` is accepted when it starts a percent-encoding (`%` and two hex digits) and no text between two `%`
  signs names a variable defined on the target (`set` there); otherwise the command is refused and says which name.
  `& | < > ^`, quotes and whitespace stay refused on Windows, with a message that says why (cmd).

## Impact

`desktape.py` (`chrome_start_cmd`, `cmd_chrome`, selftest), the `tape-runner` spec, `docs/MEASURED.md`, CHANGELOG.
