# Proposal — panel-paste

## Why

Reported on 2026-12-03 from the panel's zoomed view of a macOS target: the person needed to paste a test password
from their own clipboard into a sign-in field on the target, and nothing arrived. The page sent Ctrl+V or Cmd+V to
the target as a key combination and swallowed the browser's own paste, so the target pasted its own clipboard, not
the person's. The owner asked for a small fix, not a feature.

## What changes

- While control is on, Ctrl+V or Cmd+V (without Shift or Alt) in the zoomed view types the text of the person's own
  clipboard on the target, through the same `type` operation as typed keys: redacted in the audit, never shown on the
  page (the page shows only the character count).
- The text comes from the browser's own paste event, caught in a hidden field the key press focuses, so it needs no
  clipboard permission and works over plain http.
- With no text on the person's clipboard (or no paste event within 0.5 s), the key combination goes to the target as
  before, so the target's own clipboard still pastes. Ctrl+Shift+V and the rest are unchanged.
- At most 5000 characters, sent in pieces of 500 (the server's limit per `type`).

## Impact

`panel/panel.html` only; the server and its audit are unchanged. The `status-panel` spec gains a requirement.
