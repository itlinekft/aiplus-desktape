# Tasks: mac-address-bar

- [x] 1.1 Measure on the Mac mini where Chrome's address bar sits in the tree, how a page's fake bar comes out, and what the bar shows for https and http; `docs/MEASURED.md`, `knowledge/macos.md` [REQ: a-step-can-require-the-page-s-address-before-the-next-step]
- [x] 1.2 `check_value {address_bar: true, prefix}`: the one Edit outside every page, the scheme-less comparison, the host-ending prefix check; selftest (pass, with a scheme, http against https, query copy, look-alike host, fake bar, none, two) [REQ: a-step-can-require-the-page-s-address-before-the-next-step]
- [x] 1.3 Measure on the Mac: pass on an https page, fail on the page with a fake bar [REQ: a-step-can-require-the-page-s-address-before-the-next-step]
- [x] 1.4 `docs/tape-format.md`, `skills/desktape/SKILL.md`, CHANGELOG [REQ: a-step-can-require-the-page-s-address-before-the-next-step]
