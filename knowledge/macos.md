# macOS — what desktape knows about driving it

The base layer for macOS, published with desktape and kept up to date. Each entry says what happens, what to
do, and where it was measured. Your own notes go in your own page: `desktape.py knowledge --os macos --where`
prints where. When a note is about macOS itself, not one machine or program, offer it here (an issue or a
change to this file).

## File dialogs (Open, Save, "Add folder")

A file dialog is drawn by a system service, not by the program that opened it. The driver sees its window,
titled by the program (Claude Desktop: "Add folders to this session"), with an **empty accessibility tree**.
The driver's keys and typing go to the program's own process and never reach the dialog: Cmd+Shift+G opened
the program's find bar instead. A background click is refused. A foreground click lands, but the file list
re-sorts between reading it and clicking it.

- Use `open_file: {path: …, dialog: "<title>"}`. It types like a keyboard while the dialog is in front:
  Cmd+Shift+G, the path, Return, Return. OCR reads the Go-to field and the dialog's location before each
  Return.
- For any other key into such a window: `key: {key: …, into: "<title>", os: true}` (or `type`).
- **Never press Return in a file dialog without reading it first.** A blind Return accepts the dialog's
  starting folder, which is usually the home folder.
- The program may ask next what the place may be used for (Claude: "Allow Claude to change files in
  “Demo”?"). Read the name in that question; answer Allow only for the place you meant.

Measured: 2026-10-25, macOS 26.4, Claude Desktop's "Add folder".

## A window raised but not confirmed in front

`bring_to_front` can answer "was not verified as the frontmost process's focused window" (`focused=false`): the
window was raised, but something else holds the keyboard. Seen with the program's own file panel open, and after a
file panel stopped taking the keyboard, when it held for minutes and across a restart of the program.

- `look` still reads the window and prints `# not in front:` with the driver's verdict, the program's other
  windows on screen (a file panel is `Open`) and the system's front window. It clears the strikes.
- A click still works (an accessibility action). Keys and `open_file` check the front window and fail with their
  own sentence.
- When the program's other windows name nothing and the refusal does not go away, a person has to look at the
  screen: a prompt that the window list does not show may hold the keyboard.

Measured: 2026-10-30, macOS 26.4, Cua Driver 0.34.1, Claude Desktop.

## The driver's agent cursor is a window on top of everything

The agent cursor is an ordinary-layer window of the "Cua Driver" app, above every other window. Right after
an action, the driver's "is this window in front?" check can fail because of it, though it never takes a
key.

- desktape's macOS `into:` falls back to the system's window list and skips that window. Do the same if you
  check the front window yourself.
- For a video where the screen plays a person, `cursor: person` hides it and moves the real pointer instead.
  Where desktape does the real work, leave it on: it shows the viewer that the tool is acting.

Measured: 2026-10-25, macOS 26.4, Cua Driver 0.34.1.

## A locked screen gives empty windows

With the screen locked, window lists still answer but trees are empty and screenshots fail. A run then waits
for elements that never come.

- Check `ioreg -n Root -d1 | grep CGSSessionScreenIsLocked`. desktape stops with "the screen is locked".
- Unlock it at the machine. desktape never types a login password.

Measured: 2026-10-25, macOS 26.4.

## Permissions: four one-time approvals, for the driver's app only

Accessibility, Screen Recording, Automation of System Events, and the direct-capture consent of macOS 26 are
granted to `/Applications/CuaDriver.app`, once, at the machine (`docs/macos-setup.md`).

- **Never grant anything to SSH, Terminal or a shell.** A grant there covers every login. The driver's daemon
  holds the grants; `cua-driver mcp` reaches it.
- Start the daemon before granting (`open -n -g -a CuaDriver --args serve`), or the grant times out.
- Keep exactly one copy of CuaDriver.app. A second copy makes a second row in System Settings, and the grant
  goes to the wrong one.
- A permission prompt is a window of `universalAccessAuthWarn` ("Screen Recording", "Accessibility Access").
  **It can stay on screen after the permission was granted**, hours later, often behind other windows. When
  the driver already holds that permission (`cua-driver permissions status`), the prompt is stale. Close it
  with its "Open System Settings" button, then close System Settings; `tidy` does this. Never press "Deny"
  on it. A prompt for a permission not granted yet is the person's: tell them what to turn on and where
  (System Settings → Privacy & Security → the pane → the program's switch).

Measured: 2026-10-25, macOS 26.4, Cua Driver 0.34.1.

## Reading the screen

- The tree uses macOS roles (`AXButton`, `AXStaticText`). desktape maps them to the Windows names (Button,
  Text), so one map style serves both. A label may come from the element's description, shown in brackets.
- A checkbox's on/off state is only in the structured elements (`value` "0"/"1"). desktape writes it into the
  tree line as `[value="0"]`.
- The app's menu bar is part of every tree (hundreds of items, recent file names among them). desktape hides
  it from `look`; `look --all` shows it.
- OCR: Apple Vision on the driver's screenshot, with language correction off. It reads Hungarian accents
  correctly although Vision has no Hungarian model.
- `list_windows`' `z_index` and `is_on_screen` do not tell the stacking order; `bring_to_front`'s verdict
  does (or the system's window list, above).

Measured: 2026-10-25, macOS 26.4, Claude Desktop.

## Chrome: no page address, a password input by its subrole

- A shown Chrome window's `WebArea` has no value: the driver gives no page address at all, even with
  `--force-renderer-accessibility`. There is no `Document`/`RootWebArea` as on Windows, so `check_value` on the page
  cannot pass on a Mac. The only address is the address bar's `Edit` value, without the scheme, at the same depth as
  the page's own fields.
- `check_value: {address_bar: true, prefix: "https://host/path?"}` checks the address bar instead: the one `Edit` outside
  the `WebArea`. A page's own fake bar (an ARIA toolbar with a field labelled like the bar) is inside the web area and
  does not count (measured 2026-12-04). The bar shows no scheme for https or http, so the scheme is not compared; the
  prefix must name the host and its `/`. Chrome's program for `focus: {app: …}` is `Google Chrome`; `app: chrome`
  matches only on Windows.
- A web password input is `Edit` with `subrole: AXSecureTextField` and no `is_password`; desktape counts the subrole
  as a password field (`mac-password-subrole`).
- The window title is the page title alone (`Bejelentkezés – Google-fiók`, an en dash); the tree's Window line adds
  ` - Google Chrome`, which `focus` does not match. The program for `focus: {app: …}` is `Google Chrome`.
- A profile's new window: `open -na "Google Chrome" --args --profile-directory=<folder> --new-window <url>` over
  SSH opens it in the running Chrome, in front (measured 2026-12-05). The accounts are in
  `~/Library/Application Support/Google/Chrome/Local State` (`user_name`: Chrome's sign-in) and `<folder>/Preferences`
  (`account_info`: web sign-ins); one account can be signed in on the web in several profiles, so name the profile.
  `bring_to_front` of a Chrome window can fail to verify on a machine a person also uses ("focused=false"): look again
  before sending keys to it.
- A long window title is cut with "…" in the window list (`Your secure link to Claude is her…`): `focus` it with
  `prefix: true` on the part before the cut. Measured 2026-12-05, macOS 26.4.
- A second Chrome beside a person's own: `open -na "Google Chrome" --args --user-data-dir=<scratch>`; quit it by its
  own pid, never by name.

Measured: 2026-12-03, macOS 26.4, Chrome 158, Cua Driver 0.55.0.

## Claude Desktop: an artifact's connector consent card is in the tree

An artifact that asks for an MCP connector shows Claude Desktop's own card inside the artifact view, „This artifact
uses connectors” with `Allow “host:<server>” Continue`. It is not a system prompt: `grant` will not find it, and it
needs none. The driver sees it as ordinary elements in the artifact's `WebArea`.

- Click it by label: `click: "@artifact.connectors.allow"` in the Mac map (`{label: "Allow", role: Button, prefix:
  true}`), then `absent: "@artifact.connectors.card"`. Use a prefix: the label wraps the server name in invisible
  bidi isolates (U+2068/U+2069), so the exact text you see does not match.
- The card is modal: the page under it is missing from the tree until it closes (OCR still reads it). After that
  the page's own buttons are in the tree under `Group "User-generated artifact content"`, and an accessibility click
  on them reaches the page.

Measured: 2026-11-29, macOS 26.4, Cua Driver 0.55.0, Claude Desktop 6.28899.6.

## Clicks, keys and the pointer

- A click on an element is an accessibility action. It does not move the pointer and works on a window in
  the background.
- A pixel click needs a screenshot taken on the same driver connection first. It is refused in the
  background for a window the program's accessibility does not list (a file dialog).
- The driver's `move_cursor` jumps the pointer once per call (0.09 s locally, 0.27 s over SSH). A smooth
  move needs the helper: `cursor: person`.
- The driver's `move_cursor` warps the pointer: hover effects and the hidden Dock (autohide) do not react. The
  helper posts real mouse-moved events, which do: `glide`, or `serve` reading `move x y` lines over one kept SSH
  connection (the panel's "Follow the pointer"). Measured: 2026-11-07, macOS 26.4.
- An SSH session cannot capture the screen: `screencapture` says "could not create image from display" and ffmpeg's
  avfoundation hangs. Only the driver's app holds the screen-recording grant. Same day.
- Text typed by the helper is unicode, so the keyboard layout does not matter. Key names (`cmd+shift+g`)
  follow US key positions, which match the letters in use on a Hungarian layout too.
- A system consent prompt ("… would like to access data from other apps") is drawn by a system process the driver's
  hit test does not see. A desktop-target click on its button is refused: the point "is over" the app underneath,
  "which is not the app in front". A real click posted by the helper (`serve`: `click x y left 1`) is accepted and
  answers the prompt; the panel does this by itself for a person's click (`panel-mac-click`). Measured: 2026-11-27,
  macOS 26.4, Cua Driver 0.55.0.
- The microphone prompt of an app under test ("… would like to access the Microphone", after every install of an
  unsigned build) is a window of **"Notification Centre" on layer 21** in the system's window list (`front-at`), not of
  `UserNotificationCenter`. A `grants:` entry names that owner. The helper's real click on its "Allow" answered it
  and the app's microphone access became allowed. Measured: 2026-11-28, macOS 26.4, Cua Driver 0.55.0.
- On macOS 15.7 with a Hungarian system the same microphone prompt is the older kind: owned by
  **`UserNotificationCenter`, layer 8**, reading „… szeretne hozzáférni a mikrofonhoz” with „Engedélyezés” /
  „Nem engedélyezem”, and a full-screen Dock window on layer 20 lies above it in `front-at`, so `grant` takes the Dock
  for the window at the button and matches nothing. Three helper clicks on „Engedélyezés” and a Return key did not
  answer it, and no permission was written; killing `UserNotificationCenter` closed the prompt but recorded a *denial*
  for the app. Not decided yet: whether the Dock window takes the click or the older prompt ignores posted input
  (a person's own click on the same prompt decides it). A grant entry is per system language: its `text` and `button`
  as the prompt shows them. Reported: 2026-11-28, MacBook Air, macOS 15.7, by a project testing its own app.
- **On macOS 26 the microphone prompt's topmost window is a full-screen layer**: "Notification Centre", layer 21,
  1920x1080, with the dialog itself a `UserNotificationCenter` window (layer 8, about 260x208) under it. The click
  goes to the topmost window at the button; the prompt's text is read inside the dialog's window. **The layer stays
  after the prompt closes** (the same window, still topmost everywhere with no prompt on screen), so "the prompt
  closed" means the dialog's window left the stack, within 1 s of the click. Measured: 2026-11-29, Mac mini, macOS
  26.4, Cua Driver 0.55.0 (`grant` reads and waits this way since then).
- **A self-signed code-signing identity does not keep a microphone grant across builds.** Two builds signed with the
  same self-signed identity kept the same designated requirement, but TCC refused them without a prompt (`tccd`:
  leaf `MissingIntermediate`, `SecStaticCodeCheckValidity` -2147409622, `authValue=0`). To keep the grant across
  rebuilds the leaf needs a trusted chain (an Apple Developer ID, or a certificate whose chain the machine trusts);
  otherwise every build asks again and is answered with `grant`. Reported: 2026-11-29, by a project testing its own
  app on a Mac.

Measured: 2026-10-25, macOS 26.4, Cua Driver 0.34.1.

## Cua Driver 0.55.0 on macOS

- **A dropdown button is not opened in the background.** 0.55.0 refuses a click on an `AXPopUpButton` it takes
  for a web `<select>` (Claude Desktop's model picker, its "Add" menus): "Not opened: … In the background, opening
  its menu brings the browser window above the user's window, so nothing was sent." The same click with
  `foreground: true` opens it. The Mac map gives every PopUpButton `foreground: true`. Measured 2026-11-22.
- **The menu bar's closed menus are not in the tree.** 0.34.1 listed every item of every menu-bar menu (about 220
  lines for Claude Desktop, hidden by desktape); 0.55.0 lists only the menu-bar items themselves. Opening one with
  a click did not show its items in the next `look` (not looked into further; no map uses the menu bar).
  Measured 2026-11-22.
- **The upgrade replaces the app and keeps the permissions.** The installer stops the old daemon, swaps
  `/Applications/CuaDriver.app` in place (no side-by-side release on macOS), and Accessibility and Screen Recording
  stayed granted: no person was needed at the screen. Measured 2026-11-22, 0.34.1 to 0.55.0.

## Closing and hiding programs

- Cmd+Q quits a program with all its windows. When some of its windows must stay, minimise the others
  (Cmd+M) instead.
- A window that is minimised, or on another Space, reports `is_on_screen: false`. `tidy` leaves such a
  program running.
- A program that asks something on quit (unsaved changes) shows it as a sheet or a window. Read it and
  answer it, or keep the program; never force-kill.

Measured: 2026-10-25, macOS 26.4.

## The shell: zsh turns a word starting with "=" into a command lookup

macOS's default shell is zsh, and its EQUALS option is on: a word that starts with `=` is replaced by the path
of the command it names. So `echo =====` fails with "==== not found", and an assistant that prints a separator
line between two `cat`s gets a "1 failed" mark on a command whose real work succeeded.

- Add `setopt no_equals` to `~/.zshenv`. Every zsh reads that file, including the non-interactive ones an
  assistant's shell tool starts. Check it: `zsh -c 'echo ====='` prints `=====`.
- In your own tapes and scripts, quote such words (`echo '====='`) instead of relying on the setting.

Measured: 2026-10-25, macOS 26.4, zsh 5.9, Claude Code's shell tool in Claude Desktop.

## Recording the screen

- The driver's native recorder writes H.264 at the screen's size with a variable frame rate: few frames on a
  still screen (2.8 a second measured). Normalise the frame rate in the edit.
- Captions need `ffmpeg-full` (Homebrew, keg-only); plain `ffmpeg` has no `drawtext`.

Measured: 2026-10-25, macOS 26.4, Cua Driver 0.34.1.
