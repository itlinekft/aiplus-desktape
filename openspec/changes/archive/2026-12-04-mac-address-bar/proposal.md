# Proposal: mac-address-bar

## Why

On a Mac, Chrome's page carries no address at all (measured 2026-12-03, `docs/MEASURED.md`): the web area has no
value, and there is no `Document`/`RootWebArea` as on Windows, so `check_value` on the page cannot pass. A
credential-fill project needs to check the page's address before a `set … password: true` on a Mac. The only address
there is the browser's own address bar, an `Edit` without the scheme at the same depth as the page's own fields. The
owner decided on 2026-12-04 that this scheme-less check is enough for its first use (Google's password page; the host
is on the HSTS preload list, so Chrome never shows it over http).

## What changes

- `check_value: {address_bar: true, prefix}` checks the focused window's address bar: the one `Edit` that is outside
  every page (`WebArea`, `Document`). A page cannot place an element outside its own web area. An ARIA toolbar
  with a field labelled like the bar sits inside it (measured), so neither the bar's label nor a toolbar ancestor is
  what identifies it.
- The comparison leaves out the scheme when the bar shows none (Chrome shows none for https or http); when both the
  bar and the prefix carry one, it compares them as written. The prefix must name the host and the `/` after it, so
  `accounts.example.evil.example/` cannot pass for `accounts.example/`.
- No `Edit` outside the page, more than one, or no value: the step fails with the usual "so the steps after it were
  not run". It sends nothing.

## Impact

`desktape.py` (`check_value_arg`, `address_bars`, `address_matches`, `Runner.check_address_bar`), the selftest,
`docs/tape-format.md`, `skills/desktape/SKILL.md`, `knowledge/macos.md`, `docs/MEASURED.md`, the CHANGELOG. The
`tape-runner` requirement "A step can require the page's address before the next step" gains the address-bar form.
The `role` form is unchanged.
