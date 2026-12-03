# Tasks — panel-paste

- [x] 1.1 `panel.html`: Ctrl/Cmd+V arms a hidden field, the paste event's text is typed through `type` in pieces of 500; no text or no event sends the keys as before; over 5000 characters is refused with a toast [REQ: the-person-s-clipboard-pastes-onto-the-target]
- [x] 1.2 Test the page logic (armed, pieces, fallback, too long, released control) and the selftest; CHANGELOG [REQ: the-person-s-clipboard-pastes-onto-the-target]
- [ ] 1.3 Measure from the panel: a password pasted into a sign-in field on the Mac mini and on a Windows target; result in `docs/MEASURED.md` [REQ: the-person-s-clipboard-pastes-onto-the-target]
