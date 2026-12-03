# Proposal — mac-password-subrole

## Why

Measured on 2026-12-03 on the Mac mini (macOS 26.4, Chrome 158, Cua Driver 0.55.0): a web page's
`<input type=password>` comes from the driver as `role: Edit` with `subrole: AXSecureTextField` and no `is_password`.
desktape only reads `is_password`, so `look` does not mark the field and a `set` with `password: true` fails with
"not reported as a password field" on every Mac password field. A third-party fill that requires `password: true`
cannot work on a Mac at all.

## What changes

- An element whose `subrole` is `AXSecureTextField` counts as a password field, as `is_password: true` does: `look`
  marks it `password=yes`, and a `password: true` selector accepts it.
- Nothing else: an element with neither report is still not a password field.

## Impact

`desktape.py` (`is_password`), the selftest, the CHANGELOG, `docs/MEASURED.md`, `knowledge/macos.md`; the
`tape-runner` requirement "A selector can require a password field" names the macOS report.
