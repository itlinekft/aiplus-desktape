# Changelog

The plugin's versions, newest first ([Keep a Changelog](https://keepachangelog.com/)). Measured results are in
[`docs/MEASURED.md`](docs/MEASURED.md).

## [Unreleased]

### Added
- **A Linux desktop as a target** (`linux-target`): `os: linux` (or a host whose `uname` says Linux) connects to Cua
  Driver's Linux build in `~/.local/bin` over SSH, in the logged-in desktop session's environment, found from that
  session's own process. The AT-SPI tree reads like a Windows one (`push button` → `Button`, `entry` → `Edit`). Measured
  on GNOME/X11: `look`, a key, `record`. Wayland is not supported yet.
- **One of several same-titled windows, by its id** (`focus-window-id`): `focus: {title, window_id}` (or
  `window_id` alone) focuses exactly that window. When several windows share the title, `look` names the one it read
  (`window <id>, pid <pid>`) and lists the others' ids, and `focus` logs them. `--window` of `look`, `act` and `wait`
  takes a YAML flow mapping (`--window '{title: " - Google Chrome", suffix: true}'`) as well as a title.
- **`machine:` in a target profile:** targets that are one machine (a VM and its host) share one lock and one booking
  list, so a booking through either keeps the other out.

### Fixed
- **`look` with a map whose `window:` is a selector mapping** (`focus-window-id`): it crashed building its state
  file name from the title; it reads the window now.
- **`unlock` frees the lock in one call** when the lease it would hand back is the same project's own dead one
  (`focus-window-id`); it took two calls.
- **`chrome --url` takes a percent-encoded address** (`chrome-url-percent`): on macOS any http(s) address without
  whitespace; on Windows `%` before two hex digits, refused only when the text between two signs names a variable
  the target defines (cmd would replace it). `& | < > ^` stay refused on Windows, with the reason.

## [0.8.6] - 2026-12-05

### Added
- **`book --hold`: a machine nobody may use** (`booking-hold`), for a job that switches the machine off (a VM shut
  down while its host runs something heavy). The booking is refused while another session holds the machine now, so
  a script can book first and switch off only when that succeeded; once made it never yields to others and is never
  removed as unused, as an ordinary booking is after 5 and 10 minutes. `bookings` shows it with `hold`.

### Added
- **`desktape chrome --account EMAIL`** (`chrome-profile`): a new Chrome window in that Google account's own profile,
  in front, so a sign-in (Claude Desktop's too: it opens in the last active Chrome window) lands in the right account.
  The profile comes from the target's new `chrome_profiles:` map, else from the one profile signed in to the account;
  none or several stop with the profiles listed. `--only` closes the other Chrome windows (minimises them on a
  `tidy: minimize` machine); `--list` prints each profile with its accounts.

## [0.8.5] - 2026-12-04

### Added
- **`look --window` takes the focus forms** (`win-hotkey-guard`): `--window '{"title": " - Google Chrome", "suffix":
  true, "app": "chrome"}'` reads a browser window whose page title is not known; the header shows the title found.

### Fixed
- **No typing into the wrong window after a Win-key hotkey** (`win-hotkey-guard`): `hotkey: [win, r]` then `type`
  sent the text into the window in front (Claude Desktop, where it went out as a chat message) because the Run dialog
  opened late and behind. A `type` or `key` right after a Win-key hotkey is now refused before anything runs, unless
  it says `into:` (nothing is sent unless that window is in front) or a `focus` step comes between them.
- **`check_value {address_bar: true}` accepts a site's root**: Chrome's bar shows `example.com` for
  `https://example.com/`, so the prefix `https://example.com/` failed. A bare host now counts as the host and `/`.

## [0.8.4] - 2026-12-04

### Added
- **`check_value: {address_bar: true, prefix}` checks a page's address on a Mac** (`mac-address-bar`): Chrome on a
  Mac gives the page no address, so the `role` form could not pass there. This form reads the browser's address bar:
  the one `Edit` outside every page, which a page cannot imitate (a fake bar it draws is inside its web area,
  measured). The bar shows no scheme, so the scheme is compared only when both sides have one; the prefix must name
  the host and the `/` after it.

### Fixed
- **A password field on a Mac counts as one** (`mac-password-subrole`): the macOS driver reports a web
  `<input type=password>` only by its subrole `AXSecureTextField`, so `password: true` refused every Mac password
  field and `look` did not mark it. The subrole now counts like `is_password`.
- **Ctrl+V or Cmd+V in the panel pastes your own clipboard on the target** (`panel-paste`): the page sent the key
  combination to the target, so the target pasted its own clipboard and a password copied on the controller never
  arrived. The text of the browser's paste event is now typed on the target like typed keys (redacted in the audit,
  only its length shown); with nothing on your clipboard the keys go to the target as before. Reload the page.
- **A segment ffmpeg cannot open no longer costs the rest of the take** (`record-fail-loud` 2.1–2.2): a lost driver
  connection left a 20 MB segment with no moov atom; the concat failed on it, and the cleanup deleted the target's
  folder with 18 minutes of good segments in it. Each segment is now probed before the join and an unreadable one is
  left out (marked `unreadable`, kept as `seg-NNN.unreadable.mp4`). When the join or the download fails, every
  segment comes into the run folder, and the target's copy goes only when all came (`kept_on_target` otherwise).
- **`grant` reads the prompt's text inside the dialog itself** (`real-click-policy` 5.4): on macOS 26 the topmost
  window at the button is a full-screen dimming layer ("Notification Centre", layer 21), so the whole screen was read
  as the prompt and "Claude" in the menu bar refused the microphone prompt as naming the agent's own programs. The
  text now comes from the smallest prompt window at the button, in reading order.
- **`grant` checks that the dialog closed, not the layer above it** (`real-click-policy` 5.5): that layer stays after
  the prompt closes, so an answered prompt was reported as "still there".

### Added
- **A listed macOS prompt answered by desktape** (`real-click-policy` D3b): a target profile's `grants:` names a
  system prompt's owner, a text it shows, its button and the owner's decision behind it; `desktape.py grant
  --button Allow [--dry-run]` reads the screen, checks a prompt against the entries and answers it with one real
  click, then checks it closed. A prompt naming the agent's own programs (Claude, Cua Driver, desktape, Terminal,
  sshd, Python) is refused, and so is any prompt on a `use: personal` machine; the audit names the decision,
  never the prompt's text. An `os: true` step aimed at a prompt's own window is now refused like a point on one.
- **Taking a machine on use, not by schedule** (`fast-box-use`): `desktape.py wait --for SEL | --gone SEL |
  --window T [--timeout 30m] [--every 10]` waits on the controller until an element appears or goes, or a window
  opens. It reads on a fresh connection every poll, with no model call. It writes one run folder and one activity
  line, and exits 0 when the condition held or 1 at the timeout. `--wait-queue` (or `DESKTAPE_QUEUE=1`) on `run`,
  `look`, `act`, `tidy` and `wait` waits in a first-come line of waiters instead of stopping after 60 s, up to
  `--queue-max` (60m). A booking not used in its first 10 minutes is removed (a `noshow` activity line), and an
  unused booking now yields to another project after 5 minutes instead of 10.
- **A real click on macOS, decided by desktape** (`real-click-policy`): an `os: true` `key` or `type` step with an
  anchored `at:` on a Mac clicks for real through desktape's input helper (`key: ""` is a click alone), only when the
  system's window list has the step's window topmost at the point. A target profile's `use: test | personal` decides
  (default: `personal` with `tidy: minimize`): on a personal machine the click needs this session's own booking. A
  point on a system prompt fails with "needs a person (panel click)". The panel's helper clicks record the window's
  owner at the point.
- **A panel click reaches a macOS system prompt** (`panel-mac-click`): when the Mac's driver refuses a person's click
  from the panel because the point is over an app that is "not the app in front" (a consent prompt drawn by a system
  process), the panel sends the same click through desktape's own input helper as a real mouse click, with one audit
  line per click. Other refusals still reach the page; tapes and `act` are unchanged.
- **The panel shows each target's address** (`panel-address`): the tile header in the live grid and the status card
  give the IP the controller reaches the target on, the port when not 22, and the network: LAN, VPN (Tailscale's
  `100.64.0.0/10`), loopback or public.

### Fixed
- **A stale found address no longer hides the ssh config** (`found-address-fallback`): an address saved by
  `find --save` that does not answer is checked against the ssh config's own address; when that one shows the same
  pinned host key, desktape forgets the found address, says so in one line and connects as configured (before, a
  machine that had moved from the LAN to its VPN address failed with "No route to host" while plain `ssh` worked).
  Otherwise the warning names the found address and `find --forget`; `doctor --target` names a found address in use.
- **A lost take is never silent** (`record-fail-loud`): `record` writes `summary.json` with `"ok"` and the reason on
  every exit, prints `record FAILED:`, alerts and exits 1. A driver connection that closes mid-take (the daemon
  crashed when a Windows VM ran out of commit memory) is seen within a second instead of after two minutes, a new
  connection is opened and recording goes on in the next segment; before, the restart wrote to the closed pipe and
  the process ended with a traceback, no summary and no video. A segment under 4 KB counts as no video; a call that
  fails on a closed connection is in `audit.jsonl`. On Windows the summary gives the free commit memory at the start.

## [0.8.3] - 2026-11-23

### Added
- **`check_value` step** (`value-prefix-check`): passes only when the window's top element of a role (in Chrome the
  page's `Document`, `id: RootWebArea`) has a value, as the driver reports it, that starts with the given text;
  otherwise the steps after it do not run. Put before a `set … password: true` on a web page, it checks the page's
  address, which a window title or a substring cannot.
- **`focus` by the end of a title** (`suffix: true`): a browser window's title ends with the program and profile.

## [0.8.2] - 2026-11-23

### Fixed
- **A step's own text no longer fails it** (`typed-text-not-failure`): after a `type` or `set` step the failure-word
  check leaves out the text the step wrote, so typing "Ezt nem lehet visszavonni" into a field is not a failure;
  anything else on a new line is checked as before.

## [0.8.1] - 2026-11-22

### Fixed
- **Text that only moved no longer fails a step** (`failure-lines-moved`): after a step desktape fails on a new line
  of the window carrying a failure word; lines were compared with their indentation, so a menu that wrapped the page
  one level deeper made text already on screen (an open chat, a banner saying "nem lehet") count as new, and a
  correct click failed. Lines are now compared by content; a genuinely new failure line still fails at once.

### Added
- **`act --exclusive`, `run --exclusive`** (`exclusive-act`): while such a command runs, the same session's other
  commands on that target wait as for another session's (the wait line says `exclusive`), and it waits for the
  session's command already running. For a multi-step `act` (a sign-in) that another shell of the same agent must
  not interleave. A crashed one frees the target at once.
- **`tidy: minimize` in a target profile** (`tidy-minimize-only`): on a machine a person also works on, `tidy` (the
  step and the command) closes no program; every window it would close is minimised instead. Without the line
  `tidy` closes as before. On 2026-11-22 a tour's `tidy` quit a person's programs on their own Mac; this is the fix.

## [0.8.0] - 2026-11-22

### Changed
- **Cua Driver 0.55.0 is the pinned release** (`driver-054`; it was 0.34.1). The setup scripts install it beside the
  old one, with nothing connected to other AI tools and older releases kept; `doctor` names the version a target's
  driver reports and whether it is that target's pin. A target that stays on 0.34.1 says `driver: 0.34.1` in its
  profile.

### Security
- **The driver installer's helper is checked too** (`driver-054` D7): the release's installers load a helper
  (`_install-common.psm1`, `_install-common.sh`) that is not a release asset; without it beside them they fetch the
  live copy from cua.ai, unchecked (on 2026-11-22 the live macOS one already differed from the release's). The setup
  scripts now take it from the release's git tag and check its SHA-256 first. The Windows script also stops a running
  old driver before the installer, and stops with the command to run when an elevated one survives, instead of the
  installer waiting on a hidden question.

### Added
- **`set` takes a secret from the controller** (`secret-set`): `set: {label: …, env: NAME, secret: true}` (or
  `file:`) reads the value on the controller when the step runs, like `type`, and sets it on the named element, so a
  password field can be filled by element without the password on desktape's command line. A `set` step needs
  exactly one of `value`, `env` or `file`, and `env`/`file` need `secret: true`; both are checked before any tool call.
- **Bookings hand over, yield and tell** (`booking-handover`): `handover [ID] --to PROJECT` gives a booking to
  another project in one write, with no gap; a booking unused for 10 minutes yields to other projects' commands
  (logged as `yield`) until its own project comes back; a project kept out by a booking is noted on it, and the
  booking project's next command prints who waits; `bookings` shows how long an active booking has been unused and
  who waits; `unbook` without an ID removes the project's only booking on the target.
- **`password: true` on a selector** (`driver-054`, in progress): the step fails unless the driver reports the
  matched element as a password field, and `look` marks such elements `password=yes`. It needs Cua Driver 0.54.0 or
  later (Windows); a target still on the pinned 0.34.1 reports none, so the step fails there. desktape now reads the
  driver's version at connect and asks a 0.35.0 or later driver for the element list it reads. A target profile may
  say `driver: 0.55.0` to run another release than the pinned one (one machine moves first). A running panel
  sees an edited `driver:` line at its next connection.
- **`unique: true` on a selector** (`unique-selector`): `click`, `expect` and `set` fail when more than one element
  matches, instead of taking the first in tree order; nothing is sent.
- **`focus` can name the program** (`focus-app`): `focus: {title: Claude, app: claude}` takes only a window of that
  program, so a browser tab with the same title is not picked; when none has it, the focus fails and names the
  programs that do show the title. A `focus` given as `{title: …}` now matches the title exactly unless it says
  `prefix: true`, as a plain string does (before, the dict form always matched the start of the title).
- **The panel can step in over a booking** (`panel-override`): when another project's booking is active or a live
  run holds a target, the zoomed view offers Override — after a confirm, the person's clicks, drags and keys reach
  the machine while the booking and the run continue; the panel takes no lock, renews nothing and unlocks nothing,
  and the tile badges it as "Beavatkozás". A refused control start tells the page the override exists.

### Changed
- **The panel's live screens no longer flood the network** (`panel-bandwidth`): a Windows target's grid tile is the
  H.264 stream too, not a whole PNG every second, and driver frames (macOS, the fallback) come up to 3 s apart while
  the screen does not change (a ticking menu-bar clock does not count). Measured on Wi-Fi: about 9.9 Mbit/s
  before, 0.54 Mbit/s after.
- **The zoomed view follows the pointer faster**: the stream is relayed by sshd's own forward (`ssh -W`) and travels
  in NUT, so no parser waits for the next frame; the moved pointer shows in about 0.3 s instead of 0.5 s on the
  Windows VM.

### Fixed
- After a panel restart, Windows targets got no live stream at all: the previous run's capture still ran on the
  target and blocked new ones. A panel run's first stream on a target now ends such leftovers.

## [0.7.1] - 2026-11-18

### Fixed
- `windows/setup-target.ps1` narrowed an open SSH firewall rule to `LocalSubnet` plus the VPN addresses only. A
  controller that reaches the target from outside its subnet (a VM behind a port forward) would have been locked
  out. The rule now also admits every address in the pairing line's `from=`; the manual step in
  `docs/setup-target.md` says the same. Found in a dry run of 0.7.0 on the test VM, before any rule was changed.

## [0.7.0] - 2026-11-18

### Added
- **A setup script for a new target** (`target-installer`): `windows/setup-target.ps1` and `macos/setup-target.sh`
  do the steps of `docs/setup-target.md` in one run, skip what is already in place, and end with the report.
  Windows: run in a normal (not administrator) PowerShell window, one UAC approval for the SSH server, its firewall
  rule and an administrator's key file. Mac: Remote Login and the CuaDriver permissions stay the person's; the
  script opens the right page. Each prints the plan and the key's fingerprint and asks once; `-DryRun` /
  `--dry-run` stops after the plan, `-Yes` / `--yes` is for an agent that already has the person's yes.
- `pair` prints one command per OS that downloads the script from this release's tag, runs it only when its
  SHA-256 matches the controller's own copy, and passes the pairing line base64-encoded (PowerShell 5.1 mangles
  quotes). The request for the target's Claude names the same command: a dry run first, then `-Yes`.

### Changed
- The plugin has no `bin/` folder any more: claude.ai's organization sync refuses a plugin that has one, and the
  bare `desktape` command was on the Bash tool's PATH only. The skills call
  `uv run --quiet "${CLAUDE_PLUGIN_ROOT}/desktape.py" …`, one form for every shell, and say where uv is when it is
  not on the PATH yet.
- `docs/setup-target.md` starts with the script; the step-by-step sections stay as the fallback. The ACL of
  `administrators_authorized_keys` is set by SID: on a Hungarian Windows the name `Administrators` does not
  resolve.

## [0.6.9] - 2026-11-18

### Changed
- The README's Hungarian text calls the driven machine **célgép** (it was „vezérelt gép”, one suffix away from
  „vezérlő gép”), in the skills' and TROUBLESHOOTING's Hungarian lines too; the code and the English text keep
  `controller` and `target`. Both READMEs show what goes on which machine in one table, with the SSH client and
  server named.

## [0.6.8] - 2026-11-17

### Changed
- Installing, for someone who has never seen desktape (`install-cold-read`, from the AI+ install review of
  2026-11-17): the README (Hungarian and English) opens with "Before you start": the controller and the target in
  plain words, the Claude surfaces that run desktape (Claude Desktop's Code tab, Claude Code; not plain Chat), the
  plan, where Claude comes from, uv as the controller's one prerequisite, and the person needed once at the target.
  One default install route, an uninstall line, a many-machines note, and the new-target status measured on
  2026-11-07. The site's "Get started" is the plugin route.
- `doctor` without a target no longer says "everything is in place": it says the controller is ready, that no target
  was checked, and the command that checks one. `--local` on Linux and an unreachable target name the next step.
- `doctor --target NAME` checks that the target's Cua Driver answers (its window list), so it no longer says
  "everything is in place" with only SSH and ffmpeg checked; when the driver does not answer, the line names the
  install steps for that OS. uv installed by winget is found in winget's `Links` folder before Claude is restarted,
  and `bin/desktape.cmd` says how to install uv when it finds none (it failed silently). On Linux `doctor` prints the
  uv script as download, read, then run, never piped into a shell, as the skill requires.
- `docs/setup-target.md` tells the Claude on the target to speak the person's language; the tested-status block in
  `desktape-start` lists the new Windows 10 PC set up from that guide (2026-11-07).
- One Cua Driver procedure on Windows: `docs/windows-setup.md` §2 takes the pinned GitHub release and its SHA-256, as
  `docs/setup-target.md` does (the old cua.ai script and its hash are gone). `docs/windows-setup.md` has an uninstall
  section, and `docs/pairing.md` names both ways a target takes the pairing line.
- The `desktape` skill speaks of Windows and macOS; `desktape-start` says first that desktape needs a Claude with a
  shell, how to find the plugin folder, and where the macOS driver steps are.

### Added
- Forms a program draws itself (a Visual FoxPro program, measured) replay under `desktape run`: `settle: off` skips
  the window reads around acting steps (the window list is still checked, so a message box stops the run), an
  `os: true` click point can be anchored to the window's centre or edge or to an element's frame, in pixels, so it
  survives a width change, and `click_wait:` sets the wait between a click and its keys (`form-replay`).
- `look` reads a Chrome or Edge window a second time when the first read has no web page in it, and says when the
  page is still missing; `doctor` with a target lists a browser window whose page has no tree (`chrome-page-text`).
  Both name the cause measured on a test PC: with the display off, Chrome draws no page for any window; wake the
  display or start the browser with `--disable-features=CalculateNativeWinOcclusion`.

### Fixed
- `uv run desktape.py` on a fresh Windows machine with no Python: uv took the newest Python (3.15), for which
  PyYAML 6.0.3 has no Windows wheel, and the build failed asking for Microsoft C++ Build Tools. The script now asks
  for Python below 3.15, so uv takes 3.14 or older, which have wheels.
- A long screen recording survives the driver's recorder dying (it stopped at minute 5–6 under UI Automation load on
  Windows, silently, three times): `record` and a video run record in 4-minute segments, start a new segment when one
  stops growing, and join the parts on the target. `summary.json` lists the segments, the recorded seconds and every
  gap; captions follow the joined video's clock. `record` no longer ends with a traceback when the recorder left no
  file (`record-segments`).
- On a Windows target whose user name has an accent ("á"), recordings went into a new folder with a mangled name,
  where the fetch and the cleanup never looked, so full-screen recordings stayed on the target. desktape now reads
  the profile folder as UTF-8 and names it by `%USERPROFILE%` in cmd lines. A target used before this fix may have a
  `C:\Users\<name with a replacement character>\desktape\rec` folder to check and remove by hand.
- A `type` step is checked against the whole typed text, not its first 40 characters. A field that reads a text close
  to it (a lost keystroke) is typed again once in 16-character chunks, and the step fails with both texts if it still
  differs; `chunk: N` types in chunks from the start (`type-verify-whole`).
- On a standard (non-administrator) Windows account the daemon and the panel's helpers start: the scheduled task
  gets `/rl highest` only when `whoami /groups` shows an elevated SSH session, where before it was always given and
  refused ("Access denied") (`standard-user-daemon`).
- Two accounts on one Windows PC: when the driver's pipe answers "Access denied" because another account's daemon
  holds it (an administrator's, its session disconnected), desktape starts this account's own daemon on a pipe of
  its own (`\\.\pipe\cua-driver-<8 hex>`) and remembers it on the controller; before, `look` failed with os error 5.

## [0.6.7] - 2026-11-12

### Added
- `act` takes several steps (`desktape act 'click: Next' 'type: …' …`, or one YAML list): one connection, one focus,
  stopped at the first step that fails, the rest named as `not run:`. Three steps took 5.2–5.9 s against 8.8–9.3 s
  for three calls on the Windows VM. `--append` appends the steps that passed (`act-several-steps`).
- `act --new` ends with the window's lines that changed since the last `look`, from the tree the act already read,
  and leaves that state for the next `look --new`.

## [0.6.6] - 2026-11-12

### Added
- The plugin gives the agent a `desktape` command (its `bin/` is on the agent's PATH): a call is `desktape look …`,
  with nothing to set up first. Without `DESKTAPE_RUNS`, a command started outside desktape's own folder writes its
  run folders to `./desktape-runs`, not into the plugin's copy (`agent-efficiency`).
- A `click` or `set` whose label is not found names the window's nearest labels: `…not found (enabled); nearest:
  Button "Allow", …`.

### Changed
- An `act` reads the window list and the window once before its action, not three and two times: 4 driver calls
  before a click instead of 7; on the Windows VM a whole `act` went from a median 4.1 s to 2.6 s.

### Fixed
- A failed command's line in the activity log (the panel's recent commands) carries the failure's text; it said
  only "failed".

## [0.6.5] - 2026-11-12

### Added
- `desktape find --target NAME`: a target whose address moved (a DHCP lease after a restart) is found on this
  computer's local networks by its pinned SSH host key, without logging in anywhere; `--save` makes desktape connect
  there (`-o HostName=`, the ssh config untouched), `--forget` goes back. The panel does it by itself for a target it
  cannot reach, at most every 10 minutes, and logs the move (`find-moved-target`).

### Fixed
- The panel counts a target as reachable only when its SSH server greets; a port forward whose machine behind it hangs
  showed as reachable for hours.
- The panel's input session got a unique name even when two are made within one millisecond.
- A driver that never answers its handshake (a machine whose SSH accepts the connection and then hangs) is reported as
  "no answer to initialize within 60 s: the machine, its SSH or the driver does not respond"; the panel showed only
  "initialize".

## [0.6.4] - 2026-11-11

### Fixed
- The panel: after control was given back by itself (two idle minutes), taking a machine again failed every click with
  "session has ended" until the panel restarted. Control now closes its driver connection when it ends, and a click
  that meets an ended session is sent again in a new one.

## [0.6.3] - 2026-11-11

### Fixed
- The panel's live stream of a Windows machine on a slow network (a VM behind a port forward, about 1 MB/s) no longer
  falls seconds behind: the machine sends H.264 instead of whole JPEG frames, and the panel decodes it with its own
  ffmpeg (measured on a VM: 63 KB/s instead of 1.1 MB/s, 10 frames a second instead of 7, the pointer seen 0.4–0.9 s
  after it moved instead of 2–9 s). Without ffmpeg on the controller, or when the machine's ffmpeg cannot encode
  H.264, the stream stays MJPEG.

## [0.6.2] - 2026-11-10

### Changed
- The panel: while you control a machine, its pointer always follows your mouse (the "Follow the pointer" switch is
  gone), and your pointer over the zoomed screen is a blue arrow instead of a crosshair, next to the machine's own
  white one.

### Fixed
- Shift with an arrow key, Tab, Home, End and the like reaches the machine as a combination, so selecting with the
  keyboard works; the panel sent the key without Shift.

## [0.6.1] - 2026-11-10

### Fixed
- The panel's grid no longer flickers when screens of two shapes are shown (a 16:9 PC next to a MacBook): every
  frame set one shared shape to its own, so the grid switched layouts several times a second (measured: 200 size
  changes in 20 s, now none). The cells take the tallest shown screen's shape; a wider screen is letterboxed.
  Captions are rewritten only when they change.
- A target whose address changed in the targets file (a DHCP move, a new ssh alias) is followed by the panel; its
  live screen kept the old address until the panel was restarted.

## [0.6.0] - 2026-11-10

### Changed
- `look` prints a repeated line once with its count (`Image "Done" (invoke) ×10`), 15–30% fewer bytes on a Claude
  Desktop window; the "target … runs windows" line is DEBUG now; the skill points agents at `look --grep` and
  `look --new` (`lean-look`).

### Added
- The panel as a remote desktop (`panel-live`): a Windows machine's zoomed screen is a live stream (ffmpeg in its
  desktop session, on its loopback only, relayed over SSH; up to 15 frames a second, about 0.3 s behind), with the
  driver's frames as the fallback; **Follow the pointer** sends the mouse's moves too (hover menus, the Mac's Dock),
  through the driver on Windows and desktape's input helper (`desktape-input serve`) on a Mac; clicks and keys get a
  driver connection of their own and no longer wait for a frame; typed text goes out after 40 ms. Keys and text go
  through desktape's own input helper in the target's desktop session (`windows/desktape-input.cs`, compiled there
  with the system's .NET Framework compiler; the Mac helper's `serve`): 14–29 ms a key instead of the driver's
  occasional 2 s, with the driver as the fallback; the driver's agent cursor is off while a person drives. An open
  page reloads itself when the panel restarts, so its control works again without F5. A watched target whose driver
  daemon went away (a logout, a reboot) gets it started again by the panel: at once, then at most every 3 minutes. `move_cursor` is on
  the allowlist for the panel's control only.
- Bookings: `book --for 45m [--at 14:00] [--note …]` books a target for a project for up to 4 hours, up to 7 days
  ahead; `bookings` lists them, `unbook ID` removes one. During another project's booking, `run`, `look`, `act` and
  `tidy` stop with exit code 3 naming it; a running command is never cut off. Plain JSON files next to the lock
  files, no server.
- `activity.jsonl` next to the lock files: one line per locked command and per booking change.
- `panel`: a local web page (127.0.0.1:8645) with every target's holder, session state, bookings and recent commands,
  and a live grid of every target's screen at about 1 frame per second (columns, rate, size and full screen set in
  the page). It takes no lock; frames come from the driver's read-only `get_desktop_state`, the one tool added to the
  allowlist, only while the grid is open.
- The panel's live grid fits the window (no scrolling). A click on a screen zooms it to full screen at 1920 px and
  4 frames per second; there the first click or key takes the machine and sends clicks, the wheel and the keyboard
  to it, holding the machine's lock as `panel` until Back, two idle minutes or the panel's stop. Localhost only, with
  a per-start page token; typed text is redacted in the audit.
- A map can carry `answers:`, like a tape: they apply to every tape on that map, and a tape answer with the same
  name replaces the map's. An unplanned dialog is offered to the answers before it fails a step. Meant for pop-ups
  any tape on the app may meet, such as Claude Desktop's auto-sync card (closed with its X, never "Grant access");
  that card's answer goes into the Claude Desktop maps once its X is measured on each platform.

- Panel, zoomed view: a bar above the screen (Back, state, Esc, Start, Alt+Tab, Take over) instead of a button over
  the remote window's corner; the keyboard is locked in full screen where Chrome allows it; a double click arrives as
  one, a drag as one drag (the driver's `drag` joins the allowlist, for the panel only); a ring marks the last click.
- Panel: **Take over** a machine an agent only keeps its lease on; giving it back restores the agent's lease and
  session state. A running command and another project's booking are never taken over.
- Panel, status page: the cards fill the width, badges read in dark mode, long steps are shortened, a project's run
  of commands folds into one line, a 24-hour strip shows bookings and the current hold; a refused control is worded
  in the page's language; a stuck, blocked or failed session marks its screen red and counts in the tab's title.
- The panel's audit counts frame calls and writes one line a minute per target instead of one per frame.

- `docs/setup-target.md`: a guide for the Claude on a new target computer (Windows; macOS by its setup page;
  Linux is not a target yet): SSH server limited to the local network and VPN, the controller's pairing line, the
  pinned Cua Driver with its installer's checksum, ffmpeg, the screen kept awake with the person's yes, and a
  report to carry back. `pair NAME` without `--host` makes the key and the line and prints the request to paste
  into that Claude; `pair NAME --host …` adds the target afterwards.
- Pairing accepts the controller's VPN addresses (`100.64.0.0/10`, such as Tailscale) besides the local network's
  (`--no-vpn` leaves them out), and no longer puts container bridges (docker, br-, veth …) into `from=`.

### Fixed
- The live screens' Back from a zoomed screen keeps the grid's own full screen with its toolbar hidden; it used to
  bring the toolbar back over a grid still sized for full screen, cutting off the last row. The Full screen button is
  a toggle and says "Exit full screen" while it is on.
- The live screens' grid no longer stays sized for full screen after leaving it (its last row cut off under the
  toolbar): the frame loop redoes the layout whenever full screen, the zoom, the window or the grid's top changed.
- `unpair` on Windows now removes the line from `ProgramData\ssh\administrators_authorized_keys` too, where an
  administrator's key lives; it used to clean only the user's own file and still say "removed", and it now says so
  when the line was not there.
- Web pages (Edge, Chrome): `click` on a button outside the visible part of the window scrolls it into view first;
  before, Chromium accepted the element click and nothing happened. A web element that a few scrolls do not bring in
  fails naming where it is.
- `click: 106` that matches nothing says that a number is read as a label and that `look --full` indices belong to
  one snapshot; `look` on a missing window prints one line and exits 1 instead of a traceback.
- Windows: the driver daemon starts, and OCR and keyboard input run, when the user's profile folder has a space in its
  name: every `%USERPROFILE%` path desktape sends is quoted.
- Windows over SSH: an administrator's key login is elevated, and Cua Driver 0.34.1 refuses a pipe client whose
  elevation differs from the daemon's (os error 233). desktape now starts the daemon with the SSH session's token
  (`/rl highest`), and when it finds a daemon that refuses it, it stops that one and starts its own. Measured on a
  Windows 10 laptop: `look` connects in both cases.

## [0.5.0] - 2026-10-25

### Added
- A recording is checked while it runs: once a minute desktape reads the size of the recording file on the target.
  If it has stopped growing, a video run fails with "recording stopped growing at <time>" and runs no further step,
  and `record` stops and exits 1; both keep what was recorded, and the summary says when it last grew. The tape key
  `on_dead: alert` (or `record --on-dead alert`) only raises the alert. Measured: the driver's recorder can stop
  silently under load.
- The driver's "Video capture failed" warning (it still says "Recording started") now fails the video run or
  `record` at once, with the driver's words: on Windows the driver records through ffmpeg.

### Changed
- ffmpeg is required on a driven machine, not only for video: the Windows driver records through it, and captions
  are burned with it. `doctor` lists it without `--video`, and `doctor --target NAME` checks it on that machine over
  SSH. A video run or `record` on a target without it stops before recording, with the install command.
- On Windows, ffmpeg is found in winget's package folder in any version (newest first), then on the PATH; before, only
  the 9.0.1 path was tried. winget's `Links\ffmpeg.exe` is used last: it does not run from an SSH logon.

### Changed
- The AI+ marketplace lists the plugin as `aiplus-desktape` (aiplus-plugins d5e126c), following the rename to
  AI+ desktape. If you installed `desktape@aiplus-plugins`, remove it and add `aiplus-desktape@aiplus-plugins`
  (Claude Desktop: Customize › Plugins; Claude Code: `claude plugin uninstall desktape@aiplus-plugins`, then
  `claude plugin install aiplus-desktape@aiplus-plugins`). desktape's own marketplace is unaffected.
- The plugin's homepage is https://www.itline.hu/ai-plus/desktape/.

## [0.4.3] - 2026-10-25

### Fixed
- A last step whose click closes the tape's own window (a "Run" that starts an installer) no longer crashes the
  run after it: the check for unplanned dialogs skips the closed window, and the run ends with its summary.
- Windows' shell host (`ShellExperienceHost.exe`), listed over the desktop on some Windows 11 builds, no longer
  counts as covering a tape's window.

## [0.4.2] - 2026-10-25

### Fixed
- The settle-wait after an action no longer fails a step whose click closed its own window (a form's
  save-and-close).

## [0.4.1] - 2026-10-25

### Fixed
- `check_table` reads the grid that is on screen (a program may keep a closed list's grid in its tree, off
  screen), aims its scroll at it, and pages up before paging down, so a grid left at its last page is read whole.

## [0.4.0] - 2026-10-25

### Added
- Settle-wait: after every action the runner waits until the window stops changing (at most 5 s), and element
  waits default to the tape's `patience:` (30 s).
- A window with no button but a close control (an install toast) is logged as information, not an unplanned
  dialog.
- A `label` or `field` ending in `*` matches by its start („Ügyfelek listája*” for a tab with a row count).
- `run --repair model` (opt in): a selector that matches nothing is given once to a small model; desktape uses
  its answer only if it matches exactly one element, then writes the fix into the map. Without the flag no model
  is called.

## [0.3.1] - 2026-10-25

### Added
- `click` takes a `timeout:`: how long it waits for its target.

## [0.3.0] - 2026-10-25

### Changed
- The plugin is AI+ desktape, id `aiplus-desktape`; the repository is `itlinekft/aiplus-desktape`. The command and
  the skill stay `desktape`.

### Added
- A tape's `answers:`: prompts (a permission question, a confirmation) answered whenever they appear while the
  runner waits, not only at a planned step.

## [0.2.1] - 2026-10-25

### Changed
- The README, the plugin description and the first-run text are Hungarian first, then English.
- The licence holder and the plugin author are ITLine Kft. (MIT, as before).
- The install section names both marketplaces: ITLine's `itlinekft/aiplus-plugins` (it lists desktape) and
  desktape's own.

### Added
- `desktape-start`, a first-run skill for „hogyan kezdjem?” / "how do I start?": it runs `doctor`, says where each
  piece comes from, installs only after the person agrees, and keeps the one block of what has been tried.
- `docs/MEASURED.md`, `TROUBLESHOOTING.md` (Hungarian and English), `SECURITY.md`, this changelog.
- CI runs `claude plugin validate .` beside the selftest.

## [0.2.0] - 2026-10-25

### Added
- macOS targets, through the same Cua Driver as on Windows, with Vision OCR and captions burned on the Mac.
- `pair` / `unpair`: one computer gets its own restricted key on another, and takes it back.
- `tidy`: only the scene's programs on screen before a take.
- Row loops: a tape's steps repeat over a CSV's rows.

## [0.1.2] - 2026-10-25

### Added
- Selectors by automation id (`id:`) and by caption (`field:`).

### Fixed
- Nine runner defects found in a bug hunt before a take.

## [0.1.1] - 2026-10-24

### Fixed
- `doctor` finds `uv` when it is installed but not yet on the PATH.
- A local `@file` input is used in place.

## [0.1.0] - 2026-10-24

### Added
- desktape as a Claude plugin and its own marketplace: Claude runs `doctor`, which installs nothing and prints the one
  command per missing piece, then runs those commands one at a time with the person's approval.
- `uv run desktape.py` brings Python and PyYAML itself (PEP 723).
