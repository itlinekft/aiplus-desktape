# Tape and map format

## Tape

A tape is one YAML file. `steps:` must be the last key, so `act --append` can add to it while keeping the
file's comments.

```yaml
name: add-marketplace-dialog          # used in run folder and video names
app: Claude Desktop 3.6556 (Windows)  # free text, for the reader
map: claude-desktop-win               # optional: maps/<name>.yaml, or a path
video_pause: 1.2                      # optional: seconds after each step in video mode (default 1.2)
on_dead: fail                         # optional, video mode: a recording with a gap (its recorder died) fails the run (fail), or only alerts (alert)
typing: fast                          # optional: fast (default), human (a person's pace, video mode only) or paste
typing_cps: 7                         # optional: characters a second for `human` (default 12)
cursor: agent                         # optional: agent (default) or person (macOS, video mode only; see below)
window: { width: 1280, height: 800 }  # optional: pin the window's frame (x, y default 0) after the first focus
redact:                               # optional: boxes covered for the whole video, in screen pixels
  - { x: 0, y: 282, w: 286, h: 750 }
dialogs: ["Add marketplace"]        # optional: dialogs the tape opens on purpose; any other stops it
steps:
  - focus: "@window"
  - click: "@sidebar.customize"
  - expect: { label: "Plugins", role: TabItem }
  - caption: "Add a plugin marketplace"
  - type: "https://github.com/example/plugins.git"
```

### Steps

| Step | Argument | What it does |
|---|---|---|
| `focus` | window title, `"@window"` from the map, or `{title, prefix, suffix, app, window_id, timeout}` | brings that window to the front, restoring it if it is minimised; every later step acts on it. The title is exact unless `prefix: true` (its start) or `suffix: true` (its end: a browser's title ends with the program and the profile, the page's title in front); `app:` also requires the window's program (`claude`, `chrome`; case and `.exe` ignored), for a title that several programs show; `window_id:` (from `look`'s header, alone or with a title that must also fit) picks one of several windows with the same title |
| `click` | label, or `{label, role, prefix, nth, action}` | waits for an enabled element (up to 8 s), then clicks it through UI Automation; `action` picks e.g. `expand` or `select` |
| `expect` | label, or `{label, role, prefix, nth, timeout}` | waits for the element; fails the run if it does not appear |
| `absent` | label, or `{label, role, prefix, nth, timeout}` | waits until no such element is left; fails if one still is |
| `type` | text, or `{text, secret, typing, chunk}` | types into the focused window; `secret: true` keeps the text out of the audit log; `typing:` overrides the tape's (see below) |
| `set` | `{label\|id\|field, role, value}`, or `env`/`file` with `secret: true` instead of `value` | sets the element's value through UI Automation, not through the keyboard focus |
| `check_value` | `{role, prefix, id, timeout}` | sends nothing; passes only when the window's top element of that role (the shallowest, and the only one at that depth; `id:` narrows to that id) has a value, as the driver reports it, that starts with `prefix`, compared as written. Otherwise it waits up to `timeout`, then fails with a sentence ending "so the steps after it were not run". In Chrome: `{role: Document, id: RootWebArea, prefix: "https://host/path?"}` before a `set … password: true` checks the page's address, which a substring or a title cannot. `{address_bar: true, prefix}` reads the browser's address bar instead, for Chrome on a Mac where the page has no address: the one `Edit` outside every `WebArea`/`Document` (a page cannot put one there), compared without the scheme when the bar shows none, and a bare host as the host and `/` (a site's root, as the bar shows it); the prefix must name the host and the `/` after it (`mac-address-bar`). In a Chrome window with several tabs on Windows the top `Document` can be a hidden tab's, the bar never is (measured) |
| `key` | a key name, as Cua Driver's `press_key` takes it | presses one key |
| `hotkey` | a list of key names, as Cua Driver's `hotkey` takes them | presses a key combination. A Win-key combination (other than the window-arranging arrows) goes to the shell, whose window may open late or behind: a `type` or `key` right after it is refused unless it says `into: <window title>` or a `focus` step comes between them |
| `caption` | text | in video mode, shown from this step until the next caption, and written to the `.srt`; `""` ends the previous caption |
| `redact` | a list of `{x, y, w, h}` | in video mode, covers these screen rectangles from this step until the next `redact` step; `[]` clears them |
| `pause` | seconds | waits, in video mode only |

Any `click` or `expect` target may be written as `"@name"`, which the map expands. A name the map lacks
stops the run before the first tool call.

Matching: `label` must equal the element's accessible name, unless `prefix: true`, which matches the
start (useful when a card's label carries its description too). `role` is the UI Automation control type
as the driver reports it (`Button`, `TabItem`, `MenuItem`, `ComboBox`, …). When several elements match,
the first in tree order is used; `nth: 2` takes the second and `nth: -1` the last (for example the latest
message's `Copy`). `unique: true` fails the step instead when more than one element matches (`click` and `set` count
the enabled ones), so a secret or a destructive click cannot land on a look-alike; it cannot be combined with `nth`. `password: true`
fails the step unless the matched element is reported as a password field (`look` shows it as `password=yes`). Only
Cua Driver 0.54.0 or later reports this, on Windows; with an older driver, or where the driver does not judge it,
the step fails, because no report is not a yes.

Two more keys find a control that has no usable name; they work in `click`, `expect`, `absent`, `set` and
the `value`/`filled`/`enabled` outcomes, alone or with `label`, `role` and `nth`:

- `id:` the control's automation id, as `look` prints it (`[5] Edit [id=textEditCode …]`). Ids made only
  of digits are runtime ids: they change every time the window opens, so a tape should not use them.
- `field:` the input under a caption, for forms whose captions are separate layout items (WinForms and
  DevExpress layouts): `field: Mennyiség` finds the controls inside the frame of the caption reading
  „Me&nnyiség" (the access-key `&` and a trailing colon are ignored). An edit box often shows up twice, its
  frame and its text box; `role: Edit` takes the text box.

```yaml
- click: {id: lookUpEditProductNameSearch, foreground: true, effect: none}
- set: {field: Mennyiség, value: "5", expect: {value: {field: Mennyiség, contains: "5"}}}
- click: {field: Egységár, role: Edit, foreground: true, effect: none}
```

A selector with none of `label`, `id`, `field` or `role` stops the run before the first tool call.

With `field:` and a `role:`, any control of that role inside the caption counts, not only inputs:
`click: {field: Központi cím, role: Button}` is that field's own drop-down button.

Values a program writes with a no-break space („14 040 Ft") match a `contains:`, `shows:` or `text:` typed
with a plain space.

### Repeating steps per row: `each`

```yaml
- each:
    file: "${sorok}"                 # a .csv (`;` or `,`) or .xlsx, read on the controller
    steps:
      - click: {label: "Új (F7)", role: SplitButton, foreground: true, expect: {opens: "Tétel"}}
      - type: {text: "${row.Termék név}", effect: none}
      - set: {field: Mennyiség, value: "${row.Mennyiség}"}
      - click: {id: simpleButtonOK, foreground: true, expect: {closes: "Tétel"}}
```

The steps run once per data row, in file order, with `${row.<column>}` replaced by that row's cell. The file is
read before the run starts, so the log and `repair.md` show the real steps. An empty file, a column the file
lacks, `${row.…}` outside an `each`, or an `each` inside an `each` stop the run before the first tool call. An
uploaded file (`--var sorok=@lines.csv`) is read through `${sorok.local}`.

`window:` sets the window's position and size through the driver and reads it back; a maximised window is
restored first. Clicks by element work at any size (the Claude Desktop tour passes at 800×600 too), so
pin the frame for videos, whose framing would otherwise depend on how the window was left.

`type`, `key` and `hotkey` are sent in the foreground, which takes the keyboard focus on the target. Typed
text goes to the tape's window even if another window took the focus in between (measured).

### Videos of a real desktop: redaction

A recording shows the whole screen, including the user's own content: in Claude Desktop the sidebar lists
recent chats, pinned projects and the account on every screen. Before a video is shared, cover that
content with opaque boxes:

- `redact:` at the top of the tape covers rectangles for the whole video (the sidebar);
- a `redact:` step covers rectangles from that step until the next `redact:` step, each widened by 0.5 s
  on both ends: put it before the step that opens the content and clear it after the content is gone.

Rectangles are in the recording's pixels, which are the screen's, so pin the frame with `window:` or keep
the window maximised. A tape that redacts anything keeps no unredacted recording: the raw file is not
downloaded, and the target's copy is deleted as for every video. A box placed by hand can miss something,
so check the frames before publishing, for example one per second:

```bash
ffmpeg -i runs/<stamp>-<name>-video/<name>.mp4 -vf "fps=1,scale=480:-1,tile=6x6" sheet%02d.png
```

Each caption step holds the screen for `video_pause` too, so the screen a caption describes stays up while
it is read. `tapes/claude-desktop-demo.yaml` is a worked example.

### Guards: dialogs a tape did not plan, and clicks a map denies

A replay asks nobody before it clicks, so two checks keep it from doing what the tape did not plan:

- **An unexpected dialog stops the run.** Before every `click`, `type`, `key` and `hotkey`, and once a second
  after the last step, the runner looks for a window inside the tape's window (`look` prints it as
  `Dialog "…"`) and for a new titled top-level window of the same program (how WinForms programs open their
  dialogs). A dialog the tape does not plan stops the run with a repair bundle that names it. Planned are:
  the titles in the tape's or the map's `dialogs:` (a title, or `{title, prefix: true}`), the window of a
  `focus` step, and an `expect` or `absent` step with `role: Window`. A dialog already open when the tape
  starts counts too. `act` and `look` do not check: they are how an agent explores.
- **Another program's window on top stops the run.** After a `focus` and before every action, a window of
  another program that is on screen, above the tape's window and overlapping it, stops the run with its
  title and program named. UI Automation would reach the window anyway, but a video would record the
  covering window, and typed text could land in it. Measured on 2026-10-24: a "Biztosan bezárja az
  ablakot?" question from another program stayed on top of Claude Desktop through two passing runs until
  this guard. The driver's cursor overlay and the shell's own windows do not count. `act` and `look` only
  warn.
- **A map's `deny:` list refuses clicks**, in `run` and in `act`, on the element the selector resolved to:

```yaml
deny:
  - { label: "Delete" }                          # exact label, any role
  - { label: "Post", prefix: true, role: Button }
  - { match: "törl|delete|remove" }              # regular expression, case-insensitive, searched in the label
  - { window: "Invoices", label: "Void" }        # only in a window whose title starts with "Invoices"
```

A tape whose click step names a denied label stops before the first tool call; a click that resolves to a
denied element at run time (a prefix selector, a renamed button) stops with a repair bundle, and `act
--append` does not keep it. The list covers clicks only: a `key: Delete` or an Enter after `type` is not
matched.

### Effect checks: a step the driver accepted must also do something

The driver answers ✅ when it delivered a click or typed text, not when the program reacted. So after every
`click` and `type`, in `run` and in `act`, the runner waits up to 3 s for an effect:

- **A click** must change the window's tree (elements, values, texts) or its program's windows. A click
  on an element the driver reports as selected (a tab or radio button already chosen) is not checked.
- **A close-type button in a dialog** (OK, Cancel, Close, Save, Yes, No, Igen, Nem, Mégse, Bezárás,
  Mentés) must make that dialog go away, or open a confirmation window of the same program. "In a dialog"
  means a nested window, or a window smaller than another window of its program.
- **Typed text** must show in the window whole, or the window must at least change. `secret: true` text is not
  read back. When a field reads a text close to the typed one but not it (a keystroke lost or doubled; the field
  starts or ends like the text), the runner selects the field's content (Ctrl+A, Cmd+A on macOS) and types the
  text again in chunks of 16 characters; if it still differs, the step fails and prints both texts. A field that
  had other text before the typing loses it in that retry. `chunk: N` types in N-character pieces from the start:

```yaml
  - type: { text: "https://example.com/a/long/path/api/mcp/", chunk: 16 }
```

A step that fails this stops with `no effect: …`. For a click or text that may rightly change nothing,
write the step as a mapping with `effect: none`:

```yaml
  - click: { label: "Refresh", role: Button, effect: none }
  - type: { text: "x", effect: none }
```

Every driver call also has a deadline (6 s for an action, plus 30 ms per typed character; 15 s for a
snapshot; `DESKTAPE_CALL_DEADLINE=2` doubles them all). A call past it is written to `audit.jsonl` at that
moment as `blocked`, and the step fails; but a click that blocked because it opened a modal window of its
program (a file dialog) counts as done, if the step names that window in `expect: {opens: …}` or the
tape lists it in `dialogs:`.

### Outcomes: what a step is for

"Something changed" is not "it worked". A step can name its purpose with `expect:`. Every part must hold
within `timeout` (10 s by default), or the step fails with a sentence naming what did not happen:

```yaml
  - click: { label: Glyph, role: Button, expect: { opens: Megnyitás } }
  - open_file: { path: "${import_file}", dialog: Megnyitás,
                 expect: { value: { label: "Import fájl", contains: "${import_file}" } } }
  - click: { label: "Importálás indítása", expect: { shows: "sikeresen befejeződött", timeout: 60 } }
  - click: { label: "Megnyitás", role: Button, expect: { filled: { label: "Azonosító oszlop" } } }
```

| part | holds when | the sentence when it does not |
|---|---|---|
| `opens: <title>` | a window or dialog of the program has that title | the window 'X' did not open |
| `closes: <title>` | no window or dialog of the program has it | the window 'X' is still open |
| `shows: <text>` | the text is in the window, or in a window the step opened | 'text' did not appear in the program's windows |
| `value: {label, role?, id?, contains}` | that element's value contains the text | 'label' shows 'a', not 'b' |
| `filled: {label, role?, id?}` | that element has a row or an item (a list, a grid, a combo's items) | 'label' stayed empty |
| `enabled: {label, role?, id?}` | that control is enabled (it has actions) | 'label' is still disabled |
| `file: <path>` | the file exists on the target and is new or changed since just before the action | the file 'p' did not appear / did not change |
| `in: <title>` | (where `shows`, `value` and `filled` read, when the step has no window) | |

`opens:` only checks: the next step still works in the window it worked in before. To act inside the new
window, put `- focus: <its title>` after the step. A window the last step closes needs nothing: the run ends cleanly.

`file:` takes a path on the target; environment variables are expanded there (`%USERPROFILE%\demo\out.xlsx`).
As a step of its own, `expect: { file: …, timeout: 300 }` waits until the file exists: the way to wait for
another program, such as Claude writing a file, by its result rather than by its screen.
Every run also writes its summary to `last.json` in the runs folder (`DESKTAPE_RUNS`), so a tape can wait
for another desktape run to finish: `expect: { file: "C:\\Work\\.desktape\\runs\\last.json", timeout: 600 }`.

### Typing for a recording

`typing: human` types at about `typing_cps` characters a second, by the clock, so a slow driver call sends a
few characters at once instead of slowing the pace. It applies in video mode only; a test types fast.
`typing: paste` puts the text on the target's clipboard and pastes it with Ctrl+V (Cmd+V on macOS): long text goes in at once,
the way a person pastes it. A secret is never pasted, because it would stay on the clipboard. A step's own
`typing:` overrides the tape's:

```yaml
typing: human
typing_cps: 7
steps:
  - type: "Itt a beszállító novemberi árlistája. Vidd fel az új árakat a programba."
  - type: { text: "https://github.com/…/plugins.git", typing: paste }
```

A map entry can carry `expect:` too. It is the default for every step that uses the entry, and a step's own
`expect:` replaces it whole. With `expect:`, the effect check above gives way to the outcome.

While a step waits, **the program's own failure fails it at once**. That is a window that appeared after the
step, or a line that was not in the window before it, containing a failure word: *hiba, hibát, nem található,
nem sikerült, sikertelen, érvénytelen, nincs telepítve, nem lehet, error, invalid, failed, not found,
cannot, …* (whole words, so "0 db hibás" is not one). The step quotes the window's title and text. A map adds
words with `failure_words:`, and removes harmless phrases with `failure_ignore:`. A map for a program whose
window shows free text, such as a chat, sets `failure_lines: false`: then only a new window or dialog counts,
not a new line in the window.

**A window nobody planned** fails the step right after it, in `act` as in `run`. That is a new window of the
program that the step's `expect.opens` doesn't name and the tape's `dialogs:` doesn't list (for `act`, the
tape given with `--append`). The report lists its text and buttons. **A call that hangs** is reported by the
window in front: *'Megnyitás' (its program) is in front and does not answer; it was already open before this
step*. A run that stops sends its sentence through `DESKTAPE_ALERT_CMD`; `act` sends one when the program
reported a failure.

### Input the driver cannot deliver, data, and checking results by value

Some programs ignore input posted in the background, and some dialogs have no working UI Automation. The
Windows file dialog is one. Measured with a desktop accounting program: its path field ignored typing, a
drop-down did not open on a driver click, and the driver's typing into the file dialog hung.

```yaml
vars:
  import_file: { description: "the month's price file" }        # a default: `import_file: "C:\x.xlsx"`
steps:
  - click: { label: Close, role: Button, foreground: true }      # the driver's foreground delivery
  - open_file: { path: "${import_file}", dialog: Megnyitás }     # the standard file dialog, any language
  - type: { text: "x", into: "Some dialog", os: true }           # Windows' own input to the window in front
  - type: { env: DEMO_PASSWORD, secret: true }                   # or { file: ~/.config/…, secret: true }
  - check_table: { file: "${import_file.local}", key: "Termék kód", columns: ["Bruttó ár"] }
```

- **`${name}`** is replaced in every step before the run starts. `--var name=value` sets it, and
  `--var name=@local/file` copies the file to the target (`%USERPROFILE%\desktape\in\`, on macOS
  `~/desktape/in/`) and passes the
  target's path; `${name.local}` is the controller's path. A variable with no value stops the run before any
  tool call. `act` takes `--var` too, and appends the step with `${name}` kept.
- **`foreground: true`** on a click uses the driver's foreground delivery.
- **`timeout:`** on a click is how long it waits for its target (default 8 s), for a window that stays busy
  for a while after a save (measured: an accounting program's list tab, 10+ s after its form closed).
- **`open_file`** fills the standard Windows file dialog's file name box through the dialog's own controls,
  reads it back and presses OK, with no focus and no keyboard, so it works in any language. It fails when
  the dialog stays open, quoting a message box that came up instead. On macOS (`dialog:` defaults to
  `Open`; Claude Desktop's "Add folder" is `Add folders to this session`) the dialog belongs to a system
  service that the driver's keys never reach, so desktape types like a keyboard (`macos/desktape-input.swift`)
  while the dialog is in front: Cmd+Shift+G, the path, Return, Return. OCR reads the Go-to field before the
  first Return and the dialog's location before the second; a path that does not exist, a check that fails
  or a dialog that stays open presses Escape, which chooses nothing, and fails the step quoting what it read.
  `~/` and `$HOME` in the path are expanded. A program may ask next what the place may be used for (Claude:
  "Allow Claude to change files in “Demo”?"); that is the tape's next step, and its text names the place.
- **`into: <title>`** on `type` and `key` goes to the window in front, after checking that it is the one named.
  With **`os: true`**, it goes through Windows itself (SendKeys, from a one-off task in the desktop session).
  The keys reach whatever control has the keyboard focus in that window. On macOS `into` always raises the
  named window, takes the driver's verdict that it is in front (or the system's own window list, which skips the
  driver's agent cursor window), and sends through the driver's foreground delivery. With `os: true` the
  keys are a keyboard's instead, for a window whose input the driver cannot reach, such as a file dialog.
- **`env` / `file`** on `type` and `set` read the text on the controller when the step runs. `secret: true` is
  required, so a password is never in the tape, the audit, a report or a caption. A `set` step takes exactly one of
  `value`, `env` or `file`. For a password field, `set` is the safer form: the value goes to the named element,
  while `type` goes to whichever control has the focus.
- **`check_table`** reads a grid's headers and rows (each cell by its column's name) and compares the named
  columns with an `.xlsx` or `.csv` file, row by row, matched by `key` (`file_key:` when the file names it
  differently; `columns:` as a mapping `grid column: file column`). Numbers compare as numbers, so
  `"1 173,23 Ft"` equals `1173.23`. It fails listing every mismatch and every row the grid lacks; a passing
  check goes into the summary's `checks`. Only the rows the grid has loaded can be compared.

### Forms a program draws itself: `settle: off`, anchored points, `click_wait`

Some programs draw their own form fields (a Visual FoxPro program, measured): UI Automation sees the window, its
buttons and captions, but not the fields. Such a form is filled with Windows' own input (`key` / `type` with
`os: true`, `into:`), one click into a field and then its keys. Three tape fields make that a plain `desktape run`:

```yaml
settle: off            # no window reads around acting steps; the window list is still checked
click_wait: 1.5        # seconds between a click and its keys (default 0.3)
steps:
  - key: {key: "{HOME}${datum}", into: "Main window", os: true, at: {window: centre, dx: -232, dy: 448}}
  - key: {key: "{HOME}{DEL 10}${code}{TAB}", into: "Main window", os: true,
          at: {from: "@caption.code", dx: 140, dy: 6}, click_wait: 2}
```

- **`settle: off`** (YAML reads a bare `off` as false; desktape takes both). Around a `click`, `type`, `key` or `hotkey` the
  runner then does not wait for the window to settle, does not run the effect check and does not read the tape's
  window. It still reads the window to find what a step names (a click's selector, a `from:` anchor), still waits
  for an `expect:` the step carries, and still lists the windows after every acting step: a message box the program
  opens, and the tape does not name, stops the run before the next keys. The cost of skipping the reads: a click
  that missed goes unnoticed until a later check, so end every write by reading the values back (a `check_table`,
  an `expect`, or a read tape). Measured on a 12-step form: 5 window reads instead of 80-101, about half the time.
- **Anchored `at`** on an `os: true` step, in pixels:
  `{window: centre | left | right, dx, dy}` from the window's horizontal centre or edge, `dy` from its top (from its
  bottom when negative); `{from: <selector>, dx, dy}` from the top-left corner of an element's frame (a caption
  beside the field; `@name` comes from the map). desktape computes the screen point from the window's bounds and
  clicks it only when it falls on that window; a point outside the window fails the step without a click. A
  program that centres its forms in its window keeps a field at the same `window: centre` offset at any width. The
  fraction form `at: [fx, dy]` keeps its meaning.
- **On macOS** an anchored `at` on an `os: true` `key` or `type` step is a real click through desktape's input
  helper, not the driver's: the window is raised, desktape checks with the system's own window list that it is
  topmost at the point, clicks, waits `click_wait`, then sends the keys (`key: ""` clicks only). A point on another
  app fails without a click; a point on a system prompt (a consent or permission prompt) fails with "needs a person
  (panel click)". On a target with `use: personal` (the default with `tidy: minimize`) the click also needs this
  session's own active booking (`desktape book`).
- **`click_wait:`** (tape, or a step's own) is the wait between the click and the keys of one `os: true` step. A
  field that fills itself a moment after it gets the focus needs more than the default 0.3 s.

### Tolerance: patience, toasts, names that change

- After every action the runner waits until the window has settled (two equal reads, at most 5 s; not with
  `settle: off`), and an element
  wait lasts the tape's `patience:` (default 30 s) unless the step gives its own `timeout:`.
- A window with no button but a close control (an install toast, „Plugin removed.”) is logged, not an unplanned
  dialog. A window with any other button (OK included) still stops the run.
- A `label` or `field` ending in `*` matches by its start: `"Ügyfelek listája*"` is the tab with any row count.
  Check records with `check_table`, which matches rows by key and pages through the grid, not with `expect: {text:}`
  on a visible list.

### When a name has really changed: `run --repair model`

With `--repair model` (and the Anthropic SDK plus an API key on the controller), a `click`, `expect`, `set` or `focus`
whose selector matches nothing is given once to a small model (`--repair-model`, default `claude-haiku-5-5`) with the
step and the window's element list, typed values removed. It names the element the step meant; desktape uses it only
if it matches exactly one element, then runs the step with its usual effect and outcome checks. A fix of a map entry
is written into the map file (the old value kept in a comment); a fix of an inline step goes to `repaired.yaml` in the
run folder for you to apply. Every call is in `audit.jsonl`, `model_calls` counts them, and `repaired` in the summary
lists them. Without the flag no model is called. Leave it off in a recorded take unless the video says so.

### Prompts that come at an unplanned moment: `answers:`

Some prompts cannot be a step in the tape's order: an assistant asks about one uncertain row in the middle of a
ten-minute answer, or a program asks a first-run question only on some machines. List them under `answers:`. While
the runner waits (for an element to appear or go away, for a file, for a text), it checks each answer's `when` in
the window it is reading; when it is there, it runs the answer's steps and goes on waiting. An answer whose
prompt never comes changes nothing.

```yaml
answers:
  - name: uncertain pairing
    when: { label: "A 2. szállítólevél 4. tétele", prefix: true }
    steps:
      - caption: "Ahol bizonytalan, megkérdezi. Te döntesz."
      - pause: 4
      - click: { label: "Színes irattartók", prefix: true }
      - click: { label: Submit, role: Button }
steps:
  - …
  - absent: { label: Stop, role: Button, timeout: 1800 }     # the question is answered during this wait
```

- `when` is a selector like a step's (`label`/`prefix`/`role`/`id`/`field`, or a map name `@…`).
- An answer fires once; `once: false` lets it fire again after its prompt has gone away and come back.
- Its steps are checked before the run like the tape's own; they do not answer prompts themselves.
- The run's summary lists the answers that fired (`answered`, with the time and the second of the video).
- Answer only what the person in the scene would answer, with the answer they would give (an answer key is for
  checking; a planned answer is the person's decision, said openly in the video).
- A map may carry `answers:` too, in the same format. They apply to every tape on that map, after the tape's own;
  a tape answer with the same `name` replaces the map's. Use it for a pop-up any tape on the app may meet, such as
  Claude Desktop's "Auto-sync requires the Claude GitHub App…" card, which is closed with its X and never with
  "Grant access". Give such an answer `once: false`.
- An unplanned dialog that would fail a step is offered to the answers first: a dialog an answer closed is no
  failure. An answer's own steps are not stopped by the dialog they answer.

## Map

`maps/<app>.yaml` holds what a tape should not have to rediscover about an app:

```yaml
app: Claude Desktop
version: "3.6556.2.0 (Microsoft Store build)"
window: Claude                        # the title "@window" stands for
elements:
  plugins.add_plugin:  { label: "Add plugin", role: Button, action: expand }
  marketplace.url:     { label: "URL", role: ComboBox, prefix: true, action: expand }
notes:
  - "Plugins under Customize is a TabItem (action select), not a Button."
```

Add an entry when a tape that repeats needs it; keep one-off selectors inline in the tape.

A map may also hide regions of the window from `look` and from repair bundles (`look --all` shows them),
for noise that repeats on every screen or for the user's own items:

```yaml
ignore:
  - { from: { role: Text, label: "Pinned" }, until: { role: Group, label: "Primary pane" } }
  - { subtree: { role: Group, label: "Notifications" } }
```

`subtree` hides an element and everything indented under it; `from` / `until` hides from the first line
matching `from` up to, not including, the next line matching `until`. Name regions by fixed elements, never
by a user's chat or project names. Steps can still address elements inside a region. When a run
fails on a map entry, the repair bundle names the entry, so the fix lands in the map, not in every tape.

## What a run leaves behind

`runs/<stamp>-<name>-<mode>/`:

- `audit.jsonl` — every tool call: time, tool, arguments (secrets redacted), result, duration.
- `summary.json` — steps, passed, the failure if any, seconds, snapshots, `model_calls`.
- `repair.md` — on a failure: the step as written and as resolved, the map entry, and the window's
  elements, open dialogs and texts, without the map's ignore regions.
- video mode: `recording.mp4` (raw; not downloaded when the tape redacts), `<name>.mp4` (captions and
  boxes burned in), `<name>.srt`.

On the target, nothing that shows the screen is left behind: the recordings are deleted once they have
been copied, and `look --ocr` deletes its screenshot and its text output after reading them.

## macOS targets

The same tapes and steps work on a macOS target (`docs/macos-setup.md`). desktape reads the macOS tree in the
Windows vocabulary: roles without the `AX` prefix (`Button`, `Window`, `MenuItem`), a static text as `Text`,
a text field as `Edit`, a sheet as a dialog, and an element known only by its description labelled with it.
An expander is a `PopUpButton` and a tab a `RadioButton` in Claude Desktop, so a map is written per OS
(`maps/claude-desktop-mac.yaml`). The application menu bar is hidden from `look` and repair bundles; `--all`
shows it, and a step can still click a `MenuItem`. `look --ocr` reads the focused window with Apple Vision.
Hotkeys are the app's own: write `[cmd, …]` in a macOS tape.

## Only the scene's programs on screen: `tidy`

For recordings in general (the plugin's skill has the full list): start every take from restored data checked by
value; plan every prompt the take can raise; show an assistant only in a fresh session in its own work folder;
use the agent cursor only where desktape does the real work; and keep an answer key out of the take's inputs.


A recorded take shows only the programs its scene needs; every other window is closed, or minimised where
it must keep running (the driver's host, remote access, a window listed under `minimize:`).
A tape asks for that itself, usually as its first step:

```yaml
steps:
  - tidy: { keep: [Claude] }        # a program name, or the start of a window title; timeout: 8 by default
  - focus: "@window"
```

Every program with a titled window that is not kept is closed the way a person closes it: Cmd+Q on macOS
(the whole program), Alt+F4 on Windows (each window). The system's own windows are never touched (Finder,
the Dock, Explorer's desktop and taskbar, the driver; Explorer's folder windows do close). A macOS
permission prompt for a permission the driver already has is stale, and `tidy` closes it with its "Open
System Settings" button, then closes System Settings; a prompt for a permission not granted yet, or for
another program, is left, and the report says what to turn on and where. When
a program answers with a question ("save changes?", "terminate running processes?"), the step fails,
naming the program and quoting the question with its buttons; desktape never answers it and never
force-kills a program. Between takes, `desktape.py tidy --keep Claude` does the same without a tape.

On a machine a person also works on, its target profile says `tidy: minimize`: there `tidy` closes nothing, and
every window it would close is minimised instead (the log says "the target's profile says tidy: minimize"), so the
same tape leaves a test machine clean and a person's programs open.

What must keep running but must not show is minimised instead: `minimize:` beside `keep:`. It wins over
`keep`, and an entry may name a process exactly, which tells two windows with one title apart:

```yaml
  - tidy: { keep: [Claude], minimize: [Terminal, { pid: 5804 }] }
```

An entry is a program name or a title's start, or a mapping of `app`, `title`, `pid`, `cmdline_has` and
`cmdline_lacks` that must all hold (a command line is readable on macOS; on Windows over SSH it is not, so
use `pid`). The program hosting the driver and remote-access programs are minimised, never closed, and a
window that is already minimised is left. A key is sent only to a window that is in front after it was
raised. `desktape.py tidy --keep Claude --minimize Terminal` between takes.

## Recording a second screen: `record`

A run in video mode records its own target. When a take shows two machines side by side, the other one is
recorded on its own, for the same minutes:

```bash
desktape.py record --target mac --until-file /tmp/take-done      # or Ctrl+C, or --seconds N (at most 3600)
```

It acts on nothing and takes no lock, so a run beside it goes on. It writes the video into its own run
folder, deletes the target's copy, and records `recording_started_at` (UTC, to the millisecond) in
`summary.json`, as a video run's summary does too, so the edit lines the two videos up. On macOS the
recorder writes a frame when the screen changes (2.8 frames a second on a still screen, measured): normalise
the frame rate in the edit.

### Long recordings: segments

The driver's recorder on Windows died at minute 5–6 of a take, three times, under UI Automation load, and said
nothing. So `record` and a video run record in segments of 4 minutes (`DESKTAPE_SEGMENT_SECONDS` changes it): the
recorder is stopped and started again into `seg-002`, `seg-003`, …, and at the end the parts are joined on the target
with ffmpeg's concat, without re-encoding. A segment whose file stops growing (checked once a minute) is ended and the
next started at once. Between two segments there is a short gap (the time the recorder takes to stop and start); the
captions and the redaction boxes are moved to the joined video's clock. `summary.json` lists the segments, the
recorded seconds against the run's length, and every gap with its cause. A gap from a dead recorder makes the run
fail (exit 1 for `record`) unless the tape says `on_dead: alert`; the video is kept either way.

### A lost take is never silent

`record` ends every take with `summary.json`: `"ok": true`, or `"ok": false` with `error` naming the reason, a
`record FAILED: …` line on stderr, the alert (`DESKTAPE_ALERT_CMD`) and exit 1. Check the exit code in a take script
(`wait $REC || true` hides it). When the driver connection closes during a take (the driver daemon crashed, measured
on a Windows VM that ran out of memory), `record` sees it within a second, opens a new connection (starting the
daemon when none runs) and records on in the next segment. A segment whose file is under 4 KB holds no video (a
crashed recorder leaves a 48-byte header): it is left out of the join and listed in `gaps` as "segment N has no
video". A segment the target's ffmpeg cannot open is left out the same way and marked `unreadable` (a lost driver
connection left a 20 MB file with no moov atom); its file comes into the run folder as `seg-NNN.unreadable.mp4`.
When the join or the download fails, `record` downloads every segment's own file into the run folder
(`segment_files`) and removes the target's copy only when all of them came; otherwise `kept_on_target` names the
folder that stays. On Windows, `memory` in the summary gives the free commit memory and the driver daemon's commit at the start,
with a `warning` under 2 GB free.

## A person's pointer: `cursor: person` (macOS)

By default the driver draws its agent cursor, which glides to each element it acts on; on the Windows box
that is desktape's visible signature in a video. When a macOS screen plays the person at the computer, the
tape says so:

```yaml
cursor: person            # the agent cursor hidden; the real pointer glides to each element before the click
cursor_glide_ms: 500      # optional: how long each glide takes (default 500)
typing: human
typing_cps: 7
```

In a video run the agent cursor is hidden for that run's own session only, and before each click the real
pointer moves smoothly to the element's centre (a small helper, `macos/desktape-input.swift`, compiled on
the Mac once). The click itself is unchanged, and a glide that fails is a warning, not a failure. In test
mode the setting changes nothing; on a Windows target the run stops before its first step.
