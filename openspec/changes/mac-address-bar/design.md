# Design: mac-address-bar

## D1: The address bar is the one Edit outside every page

Measured 2026-12-04 on the Mac mini (Chrome 158, Cua Driver 0.55.0): the bar is `Edit "Address and search bar"` under
the window's `Group`, with no `Toolbar` line above it in the driver's tree; the page is `WebArea` beside it. A test
page with `<div role=toolbar>` holding `<input aria-label="Address and search bar" value="example.com/path?q=1">`
came out as `Toolbar` > `Edit "Address and search bar"` inside the `WebArea`. So toolbar ancestry would pick the
page's fake and miss the real one, and the label is both copyable and localized. Placement outside the web area is
the one thing a page cannot fake. Exactly one such `Edit` is required; a second one (a find bar, say) makes the step
fail rather than guess.

## D2: The scheme is compared only when both sides show it

Chrome's bar shows `example.com/path?q=1` for https and `neverssl.com` for http (a `Not Secure` button beside it),
so the scheme cannot be read from it. When the bar's value has no scheme, both sides are compared without it, and
the pass is logged as "compared without the scheme". When "Always show full URLs" puts one in the bar, the full
prefix is compared. This is weaker than the Windows `RootWebArea` check, and the owner has accepted that for this use.

## D3: The prefix must end the host

A scheme-less `accounts.example` would also match `accounts.example.evil.example`. The step is refused before any
tool call unless the prefix, without its scheme, has a host followed by `/`.
