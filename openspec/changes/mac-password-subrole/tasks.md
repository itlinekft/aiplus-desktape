# Tasks — mac-password-subrole

- [x] 1.1 Measure on the Mac mini how the driver reports a web password input; `docs/MEASURED.md`, `knowledge/macos.md` [REQ: a-selector-can-require-a-password-field]
- [x] 1.2 `is_password`: `subrole: AXSecureTextField` counts; selftest (marked in `look`, accepted by `password: true`, a plain Edit still refused); CHANGELOG [REQ: a-selector-can-require-a-password-field]
- [ ] 1.3 Measure on the Mac: `set {…, password: true}` on the test page's password input now sends [REQ: a-selector-can-require-a-password-field]
