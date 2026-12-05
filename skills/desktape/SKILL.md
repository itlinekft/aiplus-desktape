---
name: desktape
description: Run a desktape tape (a recorded, checked sequence of clicks and typing) against a Windows or macOS desktop program that has no API (accounting, inventory, any older desktop app), on this computer or on another Windows or macOS machine over SSH; check first what is missing and install it with the person's approval; read a failed step's repair note. Use for "import this file into the program", "run the tape", "do it in the desktop app", "record a video of it", and Hungarian jobs - importálás a programba, árak felvitele, szalag futtatása, asztali program kezelése.
---

# desktape: drive a desktop program through a recorded tape

desktape replays a **tape**: a YAML file of steps (focus a window, click a labelled control, type, open a file,
check a table by value), each with an expected outcome. It drives the program through Cua Driver (UI Automation on
Windows, the accessibility API on macOS), the way a person would, and stops at the first step whose outcome did not happen. **The runner
never calls a model.** Your job is to choose and start the right tape, give it its inputs, and report what it
measured, not to click around yourself.

## The command

```bash
uv run --quiet "${CLAUDE_PLUGIN_ROOT}/desktape.py" doctor --local     # run folders go to ./desktape-runs
```

**Below, `desktape …` is short for `uv run --quiet "${CLAUDE_PLUGIN_ROOT}/desktape.py" …`: write the whole form
every time.** Claude Code puts the plugin's folder into it when it loads this skill, and the same line runs in Bash,
Git Bash, PowerShell and cmd. There is no bare `desktape` command: the plugin ships no `bin/` folder, since
claude.ai's organization sync refuses a plugin that has one. `uv` brings Python and PyYAML itself; nothing else is
installed by hand. If `uv` is not found, look for it before installing it, and call it by its full path in place of
`uv`: `~/.local/bin/uv` (Windows: `%USERPROFILE%\.local\bin\uv.exe`, or after a winget install
`%LOCALAPPDATA%\Microsoft\WinGet\Links\uv.exe`). Its installers put it there, and a running shell may not have that
folder on its PATH yet.

## 1. Check first, every time on a new machine

```bash
desktape doctor --local            # the program runs on THIS Windows or macOS computer
desktape doctor --target NAME      # the program runs on another machine: also checks that machine over SSH
```

`doctor` installs nothing. ffmpeg is required on the driven machine (the driver records video through it). For each `MISSING` line it prints the one command that installs that piece on this
OS (`winget`, `brew`, or the tool's official script). Then:

1. Tell the person, in one sentence each, what is missing and what the command does.
2. Run the commands **one at a time**; the person approves each in the permission prompt. Never chain them,
   never pipe a downloaded script into a shell.
3. Run `doctor` again until it says `everything is in place`.

Stop and ask the person instead when:
- the **Cua Driver** is missing: it is installed in the desktop session, with a pinned version and a script
  that is read before it runs (`docs/windows-setup.md` §2 in this plugin's folder). Walk the person through it;
- a command asks for an administrator or a restart;
- `uv` was just installed and is not found yet: a new terminal (or a new session) picks up the PATH.

## 2. Run a tape

```bash
desktape run path/to/tape.yaml --host local                          # this computer
desktape run path/to/tape.yaml --target NAME                         # a named machine (~/.config/desktape/targets.yaml)
desktape run tape.yaml --host local --var import_file=@prices.xlsx   # a file input: uploaded, then ${import_file}
desktape run tape.yaml --host local --mode video                     # recorded, with the tape's captions burned in
```

- Before it starts, tell the person: **do not touch the mouse or the keyboard until it finishes**: the tape
  uses the real pointer for some steps.
- The last thing printed is a JSON summary. `"failed": null` means every step reached its outcome; `checks`
  holds what was read back by value (rows compared, mismatches). Report from the summary, never from what the
  screen seemed to show.
- A tape names its inputs under `vars:`; ask for any you do not have. Passwords come from `type: {env: …,
  secret: true}`: never put one on the command line or in a file you write.

## 3. When a step fails

The run stops and writes `desktape-runs/<stamp>/repair.md`: the step, the outcome that did not happen in plain
words ("the window 'Megnyitás' is still open", "'Termék kód' stayed empty"), and the program's own message if
it showed one. Then:

1. Tell the person what happened, quoting that sentence. If the program reported an error (a file not found, a
   rejected value), that is the answer: do not retry blindly.
2. Leave the program as it is, unless the tape has a cleanup the person agrees to.
3. Fix the tape or its map only if the person asks; re-run it from the start after a fix.

A data-changing tape (an import, a price update) is not run twice to "make sure": the second run changes the
data again. If the person keeps a backup step, it belongs before the run.

## 4. Looking without a tape

`desktape look --window "<title>" --host local` lists a window's controls, cheapest form first; `desktape act '<step>'`
does one step and checks its outcome. Use them to **build or repair a tape** with the person, not to do a
business task step by step on your own: a tape is reviewed once and then replayed the same way every time.

Several steps go in one call: `desktape act 'click: Next' 'type: {text: "x", into: "Name"}' --new` runs them on one
connection, stops at the first that fails (the rest print as `not run:`), and with `--new` ends with what changed in
the window since your last `look`, so no `look` is needed after it. `--append` appends the steps that passed.

A `click` or `set` whose label is not there names the window's nearest labels (`…not found (enabled); nearest:
Button "Allow", …`): take the right one from there instead of looking again.

Every line you read costs tokens: a full `look` at a busy window is about 5 KB. Take the full list once, then
`look --grep '<label>'` for the control you need and `look --new` after an `act` (only what changed, often under
150 bytes). Repeated lines come folded (`Image "Done" (invoke) ×12`).

## Know the operating system

Each operating system has its own traps for a program that drives its screen. Examples: a macOS file dialog
the driver cannot type into, or a Windows process query that SSH may not read. desktape keeps what it has
measured about them in two layers:

```bash
desktape knowledge                 # the target's OS: the published base first, then the person's own notes
desktape knowledge --where         # the paths, and where the person's own page goes
```

- Read it before you drive an operating system's own windows (file dialogs, permission prompts, the lock
  screen), and before you guess around something that fails.
- When you measure something new, add it to the person's own page with what happens, what to do, and the
  date and OS version. desktape never overwrites that page.
- If it is about the operating system itself, not this machine or program, tell the person it belongs in
  desktape's base page (`knowledge/<os>.md`), so the next user gets it too.

## Behave like the person at the computer

When you drive a desktop yourself (`act`, or while a tape runs), act the way its user would, at once:

- A permission prompt, a cookie or update banner, or a dialog you expect: answer it the way the person asked,
  with a real click if the program ignores UI Automation clicks (`foreground: true`). Do not leave it standing.
- A banner or a pop-up nobody asked for: close it with its X. Do not "apply", "allow" or "grant" anything the
  person did not ask for (no account or app access grants).
- In Claude Desktop, the information banner above the message box ("Permission mode is set to Auto. Claude runs on
  its own…") is closed with its X whenever it shows, before a take too: it covers the chat and says nothing the
  scene needs. Closing it changes nothing; never change the permission mode itself, and never follow its links
  ("your connectors", "Learn more"). The same goes for the GitHub "Auto-sync … Grant access" card: X only.
- A window you do not need on screen: close it, or minimise it if it has to keep running.
- Judge "done" by the outcome (the file exists, the list shows the row), not by what the screen seems to say.

## Recording a take

A recorded take must run on its own, with no person stepping in, and show only what the scene is about:

- **Start from a known state, checked by value.** Restore the program's data from a backup and read back the values
  the take will change, before every take. A take that changes data is never "tried again" on top of itself.
- **`tidy` first.** The take's first step closes every program the scene does not need and minimises what must keep
  running (the driver's own host, remote access), matched by program, not by window title (two windows can share a
  title). A minimised window is left alone. On a machine a person also uses, its profile says `tidy: minimize`
  and nothing is closed, only minimised; never run a tidy that closes programs on a person's own machine.
- **No person in the loop.** Every prompt the take can raise is planned in the tape (`dialogs:` and the step that
  answers it); an unplanned one stops the take, and the take is redone, not cut around.
- **A fresh session in its own folder.** An assistant shown in a take starts a new session in a work folder that
  holds only that job's files and instructions, with no memory of other work. If it brings up other work, redo the
  take.
- **The cursor.** Show the driver's agent cursor where the tool does the real work; turn it off where the tool only
  stages what a person does on their own computer.
- **The answer key is for checking only.** A take's inputs come from what the assistant reads in the scene (a PDF, a
  price list); the expected values are compared only after the take, never fed in.

## Sharing a machine with other projects

Several projects drive the same machines. Before a long job, look and book:

```bash
desktape bookings                                            # every machine's bookings, with project, time and note
desktape targets                                             # who holds each machine now, and its session state
desktape book --target NAME --for 45m --note "what it is for"     # from now; --at 14:00 or --at +30m for later
desktape book --target NAME --for 2h --hold --note "VM off"  # nobody may use it (switched off): refused if in use now
desktape unbook                                              # when the job is done early (ID if you have several)
desktape handover --to PROJECT                               # give your booking to a project that waits for it
```

- **Book** a video take, an end-to-end suite, or any flow with pauses longer than a few minutes. A booking is the
  project's (the work folder's name, or `DESKTAPE_LABEL`), at most 4 h, at most 7 days ahead. Booking again right
  after your own booking extends it.
- Book for the work, not for the afternoon: `--for 5m` is fine, and `unbook` as soon as you are done. A booking
  unused for 10 minutes yields to other projects anyway.
- When a command warns that another project is waiting for your booked machine, finish the step you are on and
  `handover --to` that project, or `unbook`.
- During another project's booking, `run`, `look`, `act` and `tidy` stop with exit code 3 naming the booking: pick
  another machine (`desktape bookings`) or wait; the booking project is told that you wait. Do not `unbook --force` another project's booking; that is the person's
  call.
- Your session's own commands do not wait for each other. A multi-step `act` that must not be interleaved by your
  other shells (sign-in: account, password, click) takes `--exclusive`: until it ends, your other commands on that
  target wait (the wait line says `exclusive`).
- Before a secret goes into a web page, check the page's address in the same `act`:
  `check_value: {role: Document, id: RootWebArea, prefix: "https://host/path?"}` (the browser's own value of the
  top page, not the title or the page text); it stops the steps after it when the address does not start so. Chrome
  on a Mac has no page address: there use `check_value: {address_bar: true, prefix: "https://host/path?"}` (the
  browser's own bar, outside the page; the scheme is not shown, so not compared) and `focus: {app: "Google Chrome"}`.
- A command that is already running is never cut off when a booking starts; a command started 15 min before
  another project's booking gets a warning: finish before it.
- **The panel:** `desktape panel` serves http://127.0.0.1:8645/ with every machine's holder, bookings and recent commands,
  and `#cctv` with every machine's screen live at about 1 frame per second. Watching takes no lock and acts on
  nothing. A person who clicks into a zoomed screen takes that machine (label `panel`): your commands then stop with
  exit code 3 naming `panel`; wait, do not work around it. A person may also take over your lease between two of
  your commands; when they give it back your lease and session state return, so just carry on. While a person
  watches a Windows machine zoomed, an ffmpeg capture runs there (desktape's own `live-stream.ps1`): leave it alone. Close the live view
  before a video take on a Mac (the screen-capture indicator may show).
- **A browser signed in to another Claude account** (Team vs personal) does not answer your session's Claude in
  Chrome extension: drive that browser with `look`/`act`, or let that machine's own Claude do it.

## Chrome: one Google account, one profile

Before any Google or Claude sign-in on a target, open Chrome in that account's own profile; never sign in and out
in whichever Chrome window happens to be open:

```bash
desktape chrome --list                               # each profile: folder, Chrome sign-in, web sign-ins, mapped accounts
desktape chrome --account <email> [--url https://…] # a new window in that account's profile, in front
desktape chrome --account <email> --only            # and close the other Chrome windows (minimised on a person's machine)
```

- The profile comes from the target's `chrome_profiles: {<email>: <folder>}` in the targets file, else from the one
  profile signed in to that account (Chrome sign-in first, then web sign-in). None or several: nothing starts, and
  the profiles are listed. Two profiles with the same account happen (measured): add the map line, do not guess.
- **A program's link opens in the last active Chrome window**, and so does Claude Desktop's sign-in. Run
  `chrome --account` (or `--only`) right before you press Sign in, and do not focus another Chrome window between.
- An account with no profile yet: the person signs in once in a profile of its own; then add the map line.

## Rules

- One driver session per machine: a run waits for, or stops on, another session's lock (`desktape lock`) and another
  project's booking (`desktape bookings`).
- Everything sent to the driver is logged in the run folder's `audit.jsonl`, secrets redacted.
- Only the controls a person could use are touched; a map can deny controls (`Delete`, `Log out`) outright.
