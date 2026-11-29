# Tasks — real-click-policy

## 1. Measure
- [x] 1.1 Helper `front-at <x> <y>` (any layer, owner, bounds); the panel's helper-click audit line carries it (D1, D5) [REQ: a-real-click-on-macos-is-aimed-at-one-window]
- [x] 1.2 The owner and layer of a real consent prompt (the microphone prompt: "Notification Centre", layer 21, 2026-11-28), recorded in `knowledge/macos.md` (D5) [REQ: a-click-on-a-system-prompt-needs-a-devauth-authorization]

## 2. Mechanism and policy
- [x] 2.1 `os: true` click on macOS through the helper, aimed at one window (D1) [REQ: a-real-click-on-macos-is-aimed-at-one-window]
- [x] 2.2 Target profile `use:` with its default; the lock/booking rule for real clicks (D2) [REQ: the-target-profile-decides-real-input]

## 3. Grant
- [x] 3.1 Prompt detection and the "needs a person (panel click)" refusal (D3a)
- [ ] 3.1b The authorization check (signature, expiry, nonce, target, owner, text, button), only after 3.2 (D3) [REQ: a-click-on-a-system-prompt-needs-a-devauth-authorization]
- [ ] 3.2 Agree the statement format with devauth; its binding and tool (D4) — blocked: owner decision in the devauth repo [REQ: a-click-on-a-system-prompt-needs-a-devauth-authorization]

## 5. A grant listed in the target profile (D3b, 2026-11-28)
- [x] 5.1 Profile `grants:` checked when read; `desktape.py grant --button` with `--dry-run`; the agent's own programs refused; a step aimed at a prompt's own window refused [REQ: a-grant-listed-in-the-target-profile-answers-the-prompt-it-names]
- [x] 5.2 Selftests, `targets.example.yaml`, `docs/macos-setup.md`, CHANGELOG [REQ: a-grant-listed-in-the-target-profile-answers-the-prompt-it-names]
- [x] 5.3 Measured on a Mac (2026-11-29, macOS 26.4; `docs/MEASURED.md`): a microphone prompt answered by `grant`, the owner and the OCR mapping in `docs/MEASURED.md` and `knowledge/macos.md` (with the requesting project's next engine build) [REQ: a-grant-listed-in-the-target-profile-answers-the-prompt-it-names]
  - 2026-11-28 report, macOS 15.7 (Hungarian): the prompt is `UserNotificationCenter` on layer 8 under a full-screen Dock
    window (layer 20); helper clicks did not answer it. Open: a person's own click decides whether the Dock window or
    the older prompt refusing posted input is the cause; only then a route (or none) under the Dock layer.
- [x] 5.4 The prompt's text read inside the dialog's own window (the smallest prompt window at the button), not the
  full-screen dimming layer above it; its lines in reading order. Measured cause on the Mac mini, 2026-11-29 (D3b) [REQ: a-grant-listed-in-the-target-profile-answers-the-prompt-it-names]
- [x] 5.5 The click's verdict watches the dialog's own window, not the full-screen layer that stays (D3b) [REQ: a-grant-listed-in-the-target-profile-answers-the-prompt-it-names]
- [ ] 5.6 Open, measured 2026-11-29 on the Mac mini (macOS 26.4) with no prompt on screen: the "Notification Centre"
  window (layer 21, alpha 1, 1920x1080) is topmost at every point, so `mac_real_click` takes every point for a
  system prompt and refuses an `os: true` click. Measure first whether a real click passes through it to the app
  under it, and whether it is there from login or only after a prompt; then decide whether `is_prompt` treats it as an overlay [REQ: a-real-click-on-macos-is-aimed-at-one-window]

## 4. Close
- [x] 4.1 Selftests, `docs/tape-format.md`, `targets.example.yaml`, CHANGELOG [REQ: the-target-profile-decides-real-input]
- [x] 4.2a Measured on the Mac: an agent's real click refused without a booking on a personal machine, sent with one (`docs/MEASURED.md`) [REQ: the-target-profile-decides-real-input]
- [ ] 4.2 Measured end to end on the Mac: a consent prompt answered by an agent step with a devauth authorization (after 3.2) [REQ: a-click-on-a-system-prompt-needs-a-devauth-authorization]
