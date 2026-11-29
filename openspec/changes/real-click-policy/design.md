# Design — real-click-policy

## D1. The mechanism: the helper's click, aimed at one window

On macOS a real click goes through `desktape-input` (the same CGEvent path that answered the consent prompt in
`panel-mac-click`). Before it clicks, the helper's `front` lists the on-screen windows front to back with their
bounds; desktape clicks only when the first window containing the point is the step's window (by window id, else
pid). This is the macOS form of "A real click aimed at one window" (`os_click` on Windows). `front` gains the
window bounds and a `front-at <x> <y>` form that answers the topmost window at a point, any layer, so a system
prompt (not layer 0) is seen.

## D2. Who decides: desktape's target profile

`use: test | personal` on a target profile. Default: `personal` when `tidy: minimize` (a person works there),
otherwise `test`. The difference for real input:

| | test | personal |
|---|---|---|
| real click on the step's own window | with the lock | with the lock, and an active booking of this session's label |
| real click on a system prompt (a grant) | devauth authorization | devauth authorization |

The driver's own refusal is no longer the decision: on macOS an `os: true` click does not ask the driver to click.

## D3. A grant: what it is and how it is authorized

A point whose topmost window belongs to a process the step does not name, and which is not an ordinary app window
(not layer 0, or owned by a system agent), is a prompt. A click on it is a grant. desktape requires an authorization
on standard input: a JSON statement `{target, prompt_owner, prompt_text, button, nonce, expires}` and an OpenSSH
signature over it (`ssh-keygen -Y sign -n desktape-grant`), verified with `ssh-keygen -Y verify` against the
signers file named in desktape's config (`grant_signers:`, the public key only). desktape checks: the signature, the
expiry (at most 120 s), the nonce not seen before (kept in the state dir), the target, the prompt's owner and its
OCR'd text containing `prompt_text`, and the button found by OCR inside the prompt. Any mismatch: no click, a named
failure. The private key is devauth's (its store, never readable by a session); desktape holds no secret.

## D3a. Today: a prompt needs a person

Until a devauth grant binding is decided (D4), a real click on a system prompt fails with "needs a person (panel
click)" — the way out that exists. The failure names only the field that stopped it, never the OCR'd text of a
prompt, since the log may be shared.

## D3b. A grant listed in the target profile (added 2026-11-28)

A family project reported its acoustic test blocked on a macOS microphone prompt after every unsigned engine build,
and the owner decided on 2026-11-28 (recorded in that project's decision log, AskUserQuestion "Mic Allow": "Yes,
click it") that on the test Macs desktape clicks the microphone Allow itself during tests. The decision is about one
kind of prompt, so the route names one kind of prompt:

- The target profile gains `grants:`, a list of `{owner, text, button, decision}`: the prompt's owning process (as
  the system's window list names it), a text the prompt shows (12 characters or more), the button, and where the
  owner's decision is recorded. The controller's targets file is the owner's machine-local config, the same place
  that already says what a target is for (`use:`); nothing of it is in this repository.
- `desktape.py grant --button <label>` (with `--dry-run`) takes the target's lock, OCRs the whole screen (the
  driver's desktop picture: a window read does not show a prompt), and for each line that reads exactly the button
  asks the system's window list what is topmost there. Only a prompt (D3) counts. The OCR'd lines inside that
  prompt's bounds must contain the grant's text, and its owner must be the grant's owner. Then one real click
  through the input helper, and a re-read until the prompt's window is gone (4 s), else a failure.
- **The prompt's bounds are the dialog's own window** (fixed 2026-11-29 from a report of the requesting project):
  on macOS 26.4 the topmost window at the button, "Notification Centre" on layer 21, is a full-screen dimming layer
  (1920x1080); the dialog itself is a `UserNotificationCenter` window on layer 8 (260x208) under it. Reading the text
  inside the topmost window's bounds read the whole screen, so "Claude" in the menu bar and in the Claude window
  behind refused the prompt as naming the agent's own programs. The text is now read inside the smallest prompt
  window (D3) in the stack at the button, its lines in reading order (top to bottom, left to right; the title wraps
  over three lines); the owner the grant names stays the topmost one, the window the click lands on.
- **The prompt is gone when the dialog's window is** (fixed 2026-11-29 from the first real answer): the full-screen
  layer is not the prompt's. It was still topmost everywhere after the prompt closed, and later with no prompt on
  screen. Watching it reported "still there" although the click had allowed the microphone (TCC `auth_value` 2) and
  the dialog had left the stack within 1 s. `grant` now waits for the dialog's own window to leave the stack.
- **Only on a `use: test` target.** A personal machine's prompts stay a person's (D3a), whatever its profile lists:
  the requester asked for test machines only, and the owner answered for the Mac mini the same day by making it
  `use: test` in its profile (`tidy: minimize` stays there).
- **The agent's own reach stays out**, as devauth advised: a grant whose text, or a prompt whose OCR'd text, names a
  program the agent runs through (Claude, Cua Driver, desktape, Terminal, iTerm, sshd, ssh-keygen, Python) is
  refused, the grant when the profile is read, the prompt at the click. macOS attributes a prompt to the responsible
  program, so an engine started from a terminal asks in the terminal's name and is refused; start it as its own app.
- The audit line (`tool: grant`) names the owner, the button, the decision and the point, never the prompt's text.
- An `os: true` step aimed at a prompt's own window is a prompt click too and is refused the same way (the earlier
  check looked only at a point covered by a prompt).

This is not the signed route of D3/D4, and does not replace it: it covers exactly the prompts the owner listed, for
the machine whose profile lists them. A prompt nobody listed still needs a person or, later, a devauth
authorization. Measured 2026-11-28 (D5, task 1.2): the microphone prompt's window is owned by "Notification Centre" on layer
21, not by `UserNotificationCenter` as the driver's refusal suggested; a grant names the owner as the window list
does. The `grant` command itself answering a real prompt is task 5.3.

## D4. The devauth side (owned by the devauth repo; blocked on an owner decision there)

The devauth repo answered 2026-11-27: in that repo a macOS TCC consent is written down as the person's act, so a
signed grant needs the owner's decision recorded in a devauth session (his words verbatim in a change's
proposal), not a bus request. It recommends keeping out, even then, a consent that widens the agent's own reach (the
measured prompt granted Claude itself access). If the owner decides for it, the format keeps `ssh-keygen -Y` with
namespace `desktape-grant` and a public-key-only signers file, plus: sign and verify the exact canonical bytes
(sorted keys, no whitespace); add `binding` (the catalogue entry's name) and `machine` (the target's SSH host key
fingerprint); `expires` an absolute UTC time capped at now+120 s; the nonce set stays.

The original proposal for D4 follows.

A catalogue entry kind for a grant binding (machine, prompt owner, prompt text, button), owner-approved like any
other; a tool (or a `devauth_type` form) that, for an approved binding, signs the statement and runs desktape's
pinned script with it on stdin. The model names the binding; it never holds the key.

## D5. Measured before relied on

The owner of the 2026-11-27 consent prompt was not recorded. The panel's helper-click audit line gains the
`front-at` answer, so the next prompt names its owner; D3's "system-owned" rule is fixed from that measurement.

## Open

- Whether UAC on Windows (secure desktop) can be reached at all: out of scope, it stays the person's.
- The prompt owners differ per macOS release; the rule names layer and owner, measured per release in
  `knowledge/macos.md`.
