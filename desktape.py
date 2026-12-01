#!/usr/bin/env python3
# /// script
# requires-python = ">=3.9,<3.15"   # 3.15: no PyYAML wheel yet, and uv picks the newest (measured)
# dependencies = ["pyyaml>=6.0"]
# ///
"""desktape — drive a remote desktop through Cua Driver over SSH: run a YAML tape, look, act.

  desktape.py run TAPE [--mode test|video]       a tape, as a test or as a captioned video
  desktape.py look [--window T] [--ocr] [--full]  what the window shows, cheapest form first
  desktape.py act 'STEP' ['STEP' …] [--new] [--append TAPE]  steps on one connection; the passed ones appended
  desktape.py wait --for SEL | --gone SEL | --window T [--timeout 30m] [--every 10]  wait on the controller
  desktape.py lock | unlock                       who holds the target; give this session's lock back
  desktape.py status [--json]                     the session's state, last good step, strikes
  desktape.py targets                             the named targets, with lock and status
  desktape.py book --for 45m [--at 14:00] [--note T]  book the target for this project; bookings;
                                                  unbook [ID]; handover [ID] --to PROJECT
  desktape.py panel [--port 8645]                 a local web page: every target's lock, bookings and live screen
  desktape.py doctor [--local] [--video]          what this machine still needs, with the command for each
  desktape.py --selftest                          offline checks, no host needed

Target: --host user@host or --target NAME, else DESKTAPE_TARGET, else DESKTAPE_HOST, else the default in
~/.config/desktape/targets.yaml (named targets with host, user, SSH key, label and note; see
targets.example.yaml).
Test mode runs as fast as the UI allows. Video mode records the screen (Cua start_recording), pauses
between steps, and burns the tape's captions into the video afterwards.
Every tool call is appended to runs/<stamp>/audit.jsonl. Only tools on ALLOWED can be called.
One session drives a target at a time: run, look and act wait for, or stop on, another session's lock, and
another project's booking.
Every driver call has a deadline, and a click or typed text must show an effect; three failed steps in a
row stop `act` until a `look` (stuck.md), and DESKTAPE_ALERT_CMD hears about a blocked or stuck session.
The runner never calls a model (design D1): a failed run writes runs/<stamp>/repair.md for the agent
that drives it, which patches the tape or the map.
"""
import argparse, base64, contextlib, difflib, glob, hashlib, io, ipaddress, csv, json, logging, os, queue, random, re, shutil, subprocess, sys, tempfile, threading, time

import yaml

logger = logging.getLogger("desktape")
HERE = os.path.dirname(os.path.abspath(__file__))


def default_runs(env=os.environ, cwd=None):
    """Where run folders go (claude-plugin): DESKTAPE_RUNS when set; else `runs/` inside desktape's own folder, and
    `desktape-runs/` in the working directory anywhere else, so a plugin's copy is never written to
    (agent-efficiency D2)."""
    if env.get("DESKTAPE_RUNS"):
        return os.path.expandvars(os.path.expanduser(env["DESKTAPE_RUNS"]))
    cwd = os.path.abspath(cwd or os.getcwd())
    if cwd == HERE or cwd.startswith(HERE + os.sep):
        return os.path.join(HERE, "runs")
    return os.path.join(cwd, "desktape-runs")


RUNS = default_runs()
EXE_AT = r"%USERPROFILE%\.cua-driver\packages\releases\{}-x86_64-pc-windows-msvc\cua-driver.exe"
DRIVER_VERSION = "0.55.0"   # the pinned Cua Driver (driver-054: 0.34.1 before; `driver:` in a profile overrides it)
EXE = EXE_AT.format(DRIVER_VERSION)
TARGET_DRIVER = {}    # host string -> a profile's `driver:` version (driver-054 D4: one target at a time)
DRIVER_PINS_READ = [None]   # the targets file's mtime when TARGET_DRIVER was filled
TARGET_TIDY = {}      # host string -> "minimize" when tidy must close nothing there (tidy-minimize-only D1)
TARGET_USE = {}       # host string -> "test" | "personal" (real-click-policy D2)
TARGET_GRANTS = {}    # host string -> [{owner, text, button, decision}] (real-click-policy D3b)
TARGET_CHROME = {}    # host string -> {account (lower case): Chrome profile folder} (chrome-profile D1)
TARGET_MACHINE = {}   # host string -> the machine it shares one lock and booking list with (linux-target D4)
TARGET_SESSION = {}   # host string -> {DISPLAY, XAUTHORITY, DBUS_SESSION_BUS_ADDRESS} a Linux profile names (linux-target D2)
# agent-efficiency D3: the driver tools that only read; any other call may change the screen
READ_TOOLS = {"list_windows", "get_window_state", "get_recording_state", "get_desktop_state", "get_screen_size",
              "screenshot"}
ALLOWED = {"list_windows", "bring_to_front", "get_window_state", "click", "type_text", "press_key",
           "hotkey", "scroll", "start_recording", "stop_recording", "get_recording_state",
           "set_window_frame",   # geometry only, for a tape's `window:` (runner-robustness D2)
           "set_value",          # a field's value, like typing, where a control hides its items (data-driven-import D1)
           "set_agent_cursor_enabled",   # only to hide the agent cursor for a `cursor: person` video (person-cursor D1)
           "get_desktop_state",   # read-only whole-screen PNG, for the panel's live screens (booking-and-panel D6)
           "drag",                # only the panel's control sends it, for a person's drag (panel-polish D2)
           "move_cursor"}         # only the panel's control sends it, the pointer following the mouse (panel-live D2)
DEFAULT_HOST = None   # no built-in host: set DESKTAPE_HOST or pass --host


def host_default():
    return os.environ.get("DESKTAPE_HOST") or DEFAULT_HOST


# ---- named targets (target-profiles) ----------------------------------------------------------------

SSH_OPTS = {}         # host string -> extra ssh/scp options, from the target's profile (an identity file)
HOMES = {}            # host string -> the target user's home folder, asked once
TARGET_FIELDS = {"host", "user", "identity", "label", "note", "alert_cmd", "call_deadline", "os", "paired", "driver",
                 "tidy", "use", "grants", "chrome_profiles", "machine", "display", "xauthority", "dbus"}
TIDY_MODES = ("close", "minimize")
USES = ("test", "personal")        # real-click-policy D2
GRANT_FIELDS = {"owner", "text", "button", "decision"}     # real-click-policy D3b: all four required


def targets_path():
    if os.environ.get("DESKTAPE_TARGETS"):
        return os.environ["DESKTAPE_TARGETS"]
    base = os.environ.get("APPDATA") if os.name == "nt" else \
        (os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"))
    return os.path.join(base or "", "desktape", "targets.yaml")


def load_targets(path=None):
    """The targets file: {"default": name or None, "targets": {name: profile}}. No file: no targets."""
    path = path or targets_path()
    if not os.path.exists(path):
        return {"default": None, "targets": {}, "path": path}
    try:
        doc = yaml.safe_load(open(path, encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        raise ValueError(f"{path} is not valid YAML: {e}") from None
    targets = doc.get("targets") or {}
    if os.path.abspath(path) == os.path.abspath(targets_path()):
        TARGET_DRIVER.clear()                   # driver-054 D4: a `driver:` line removed from the file is gone too
        TARGET_TIDY.clear()
        TARGET_USE.clear()
        TARGET_GRANTS.clear()
        TARGET_CHROME.clear()
        TARGET_MACHINE.clear()
        TARGET_SESSION.clear()
        DRIVER_PINS_READ[0] = os.path.getmtime(path)
    for name, t in targets.items():
        if not isinstance(t, dict) or not t.get("host"):
            raise ValueError(f"{path}: target {name!r} needs a host (an address, user@address, or local)")
        extra = set(t) - TARGET_FIELDS
        if extra:
            raise ValueError(f"{path}: target {name!r} has unknown fields {sorted(extra)}; known: {sorted(TARGET_FIELDS)}")
        if t.get("os") is not None and t["os"] not in OSES:
            raise ValueError(f"{path}: target {name!r} has os {t['os']!r}; known: {', '.join(OSES)}")
        if t.get("driver") is not None:          # driver-054 D4: this target runs another Cua Driver than the pin
            if not re.fullmatch(r"\d+\.\d+\.\d+", str(t["driver"])):
                raise ValueError(f"{path}: target {name!r} has driver {t['driver']!r}; write a version like 0.55.0")
            TARGET_DRIVER[ssh_host(t)] = str(t["driver"])
        if t.get("tidy") is not None:            # tidy-minimize-only D1: a person's machine: tidy closes nothing
            if t["tidy"] not in TIDY_MODES:
                raise ValueError(f"{path}: target {name!r} has tidy {t['tidy']!r}; known: {', '.join(TIDY_MODES)}")
            if t["tidy"] == "minimize":
                TARGET_TIDY[ssh_host(t)] = "minimize"
        if t.get("use") is not None and t["use"] not in USES:     # real-click-policy D2
            raise ValueError(f"{path}: target {name!r} has use {t['use']!r}; known: {', '.join(USES)}")
        TARGET_USE[ssh_host(t)] = t.get("use") or ("personal" if t.get("tidy") == "minimize" else "test")
        if t.get("grants") is not None:          # real-click-policy D3b: prompts the owner lets desktape answer
            TARGET_GRANTS[ssh_host(t)] = check_grants(path, name, t["grants"])
        if t.get("chrome_profiles") is not None:  # chrome-profile D1: an account's own Chrome profile on this machine
            TARGET_CHROME[ssh_host(t)] = check_chrome_profiles(path, name, t["chrome_profiles"])
        if t.get("machine") is not None:          # linux-target D4: targets that are one machine share one lock
            if not re.fullmatch(r"[\w.@-]+", str(t["machine"])):
                raise ValueError(f"{path}: target {name!r} has machine {t['machine']!r}; use letters, digits, . @ - _")
            TARGET_MACHINE[ssh_host(t)] = str(t["machine"])
        session = {v: str(t[k]) for k, v in LINUX_SESSION_KEYS.items() if t.get(k) is not None}
        if session:                               # linux-target D2: the desktop session, when it is not found
            if t.get("os") not in (None, "linux"):
                raise ValueError(f"{path}: target {name!r}: {', '.join(sorted(k for k in LINUX_SESSION_KEYS if t.get(k)))} "
                                 "only apply to a Linux target")
            TARGET_SESSION[ssh_host(t)] = session
    if doc.get("default") and doc["default"] not in targets:
        raise ValueError(f"{path}: default {doc['default']!r} is not a target; known: {sorted(targets)}")
    return {"default": doc.get("default"), "targets": targets, "path": path}


def check_grants(path, name, grants):
    """real-click-policy D3b: a target's `grants:`, each {owner, text, button, decision}, all non-empty strings. The
    text must be specific (12 characters or more) and must not name the agent's own programs."""
    if not isinstance(grants, list) or not grants:
        raise ValueError(f"{path}: target {name!r} has grants that are not a list of entries")
    for i, g in enumerate(grants, 1):
        if not isinstance(g, dict) or set(g) != GRANT_FIELDS or \
                not all(isinstance(g[k], str) and g[k].strip() for k in GRANT_FIELDS):
            raise ValueError(f"{path}: target {name!r} grant {i} needs exactly {sorted(GRANT_FIELDS)}, each a text")
        if len(g["text"].strip()) < 12:
            raise ValueError(f"{path}: target {name!r} grant {i}: text {g['text']!r} is too short to name one prompt")
        if agent_own_named(g["text"]):
            raise ValueError(f"{path}: target {name!r} grant {i}: a prompt that names the agent's own programs "
                             "widens the agent's own reach; that stays a person's act")
    return [{k: g[k].strip() for k in GRANT_FIELDS} for g in grants]


CHROME_DIR = re.compile(r"[A-Za-z0-9 _.-]+")     # chrome-profile D2: a profile folder that cannot break a command line


def check_chrome_profiles(path, name, m):
    """chrome-profile D1: `chrome_profiles: {account: profile folder}`, accounts compared in lower case."""
    if not isinstance(m, dict):
        raise ValueError(f"{path}: target {name!r} chrome_profiles must map an account to a Chrome profile folder")
    out = {}
    for acct, folder in m.items():
        if not isinstance(acct, str) or "@" not in acct or not isinstance(folder, str) \
                or not CHROME_DIR.fullmatch(folder) or folder.strip(" .") != folder:
            raise ValueError(f"{path}: target {name!r} chrome_profiles: {acct!r}: {folder!r} is not an account and a "
                             "profile folder (letters, digits, space, _ . -)")
        out[acct.strip().lower()] = folder
    return out


def ssh_host(t):
    """The ssh destination of a profile: `local`, `user@address`, or the address as written."""
    if t["host"] == "local" or "@" in t["host"] or not t.get("user"):
        return t["host"]
    return f"{t['user']}@{t['host']}"


def choose_target(cli_host=None, cli_target=None, env=None, cfg=None):
    """(host string, target name or None) in the order --host/--target, DESKTAPE_TARGET, DESKTAPE_HOST,
    the file's default. Applies the profile: its identity file to SSH, alert_cmd and call_deadline to the
    environment unless the environment sets them."""
    env = os.environ if env is None else env
    if cli_host and cli_target:
        raise ValueError("give --host or --target, not both")
    if cli_host:
        return cli_host, None
    cfg = cfg if cfg is not None else load_targets()
    name = cli_target or env.get("DESKTAPE_TARGET")
    if not name and env.get("DESKTAPE_HOST"):
        return env["DESKTAPE_HOST"], None
    name = name or cfg["default"]
    if not name:
        return DEFAULT_HOST, None
    if name not in cfg["targets"]:
        raise ValueError(f"no target {name!r} in {cfg['path']}; known: {', '.join(sorted(cfg['targets'])) or 'none'}")
    t = cfg["targets"][name]
    host = ssh_host(t)
    if t.get("identity"):
        SSH_OPTS[host] = ["-i", os.path.expanduser(t["identity"]), "-o", "IdentitiesOnly=yes"]
    if t.get("alert_cmd"):
        env.setdefault("DESKTAPE_ALERT_CMD", str(t["alert_cmd"]))
    if t.get("call_deadline"):
        env.setdefault("DESKTAPE_CALL_DEADLINE", str(t["call_deadline"]))
    if t.get("os") and host != "local":
        TARGET_OS[host] = t["os"]                  # macos-target D2: declared, so nothing is asked over SSH
    logger.debug("target %s: %s (%s)", name, host, t.get("label") or "no label")
    return host, name


# Telemetry, update check and run_script off for every driver process, not only for the daemon.
DRIVER_ENV = {"CUA_DRIVER_RS_TELEMETRY_ENABLED": "false", "DO_NOT_TRACK": "1",
              "CUA_DRIVER_RS_UPDATE_CHECK": "false", "CUA_DRIVER_DISABLE_RUN_SCRIPT": "1"}
PIPE = r"\\.\pipe\cua-driver"
PIPES = {}            # host string -> the account's own pipe, once the shared one answered "Access denied"


def account_pipe(host):
    """standard-user-daemon: the pipe of the SSH account's own daemon, for a PC where another account's daemon holds
    PIPE (an administrator's, its session disconnected, while a standard account is at the console: measured
    2026-11-14). Hex of the account name, as a name may not be ASCII."""
    user = host.rsplit("@", 1)[0] if "@" in host else host
    return PIPE + "-" + hashlib.sha1(user.encode("utf-8")).hexdigest()[:8]


def pipes_path():
    """Where the controller remembers which targets use their account's own pipe: a denied connect costs 6.4 s
    (the driver retries; measured 2026-11-14), so only the first call on a target pays it."""
    return os.path.join(os.path.dirname(lock_dir()), "pipes.json")


def known_pipe(host):
    if host not in PIPES:
        try:
            PIPES.update({h: p for h, p in json.load(open(pipes_path(), encoding="utf-8")).items() if h not in PIPES})
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            logger.warning("the remembered driver pipes in %s were not read: %s", pipes_path(), e)
    return PIPES.get(host)


def remember_pipe(host, pipe):
    PIPES[host] = pipe
    try:
        os.makedirs(os.path.dirname(pipes_path()), exist_ok=True)
        try:
            cur = json.load(open(pipes_path(), encoding="utf-8"))
        except (OSError, ValueError):
            cur = {}
        cur[host] = pipe
        json.dump(cur, open(pipes_path(), "w", encoding="utf-8"), indent=1)
    except OSError as e:
        logger.warning("the driver pipe of %s was not remembered in %s: %s", host, pipes_path(), e)
# One-off tasks in the desktop session start PowerShell through a headless console host: with Windows Terminal as
# the default terminal (Windows 11), `-WindowStyle Hidden` still flashed a terminal window on screen, and into a
# recording (measured: 8 flashes in one take; one hosted the driver and could be closed by mistake).
HIDDEN = "conhost.exe --headless "
# An SSH key login of an administrator gets the elevated token, and cua-driver 0.34.1 refuses a pipe client whose
# elevation differs from the daemon's ("service named-pipe connection rejected before request parsing", os error
# 233; measured 2026-10-29 on a laptop whose account is in Administrators). So over SSH the daemon task runs with
# the highest token the account has: elevated for an administrator, the plain one otherwise. A local controller
# runs unelevated, so its daemon does too. A standard account cannot create a `/rl highest` task at all ("Access
# denied", measured 2026-11-13), so the flag is given only when the token is elevated (standard-user-daemon).
RL_SSH = " /rl highest"
ELEVATED_SID = "S-1-16-12288"   # Mandatory Label\High Mandatory Level: `whoami /groups` lists it for an elevated token
RL = {}               # host string -> RL_SSH or "", asked once


def rl_flag(t):
    """The schtasks run level for a task in the target's desktop session (standard-user-daemon): `/rl highest`
    when the token desktape runs with on the target (the SSH session's, or this process's for `local`) is
    elevated, nothing otherwise. Cached per host."""
    if t.host not in RL:
        r = t.sh("whoami /groups")
        if r.returncode:
            logger.warning("whoami /groups failed on %s (%s): tasks run unelevated", t.host,
                           (r.stderr or r.stdout).strip()[:200])
        RL[t.host] = RL_SSH if ELEVATED_SID in r.stdout else ""
        logger.debug("target %s: token %s", t.host, "elevated" if RL[t.host] else "not elevated")
    return RL[t.host]
# macos-target D1: on a Mac the installer links this into /Applications/CuaDriver.app; `mcp` proxies to the app's
# daemon, which holds the Accessibility and Screen Recording grants (not SSH, not this process)
MAC_DRIVER = "~/.local/bin/cua-driver"
OSES = ("windows", "macos", "linux")
TARGET_OS = {}        # host string -> "windows" | "macos" | "linux": a profile's `os:`, or asked once (macos-target D2)
LINUX_SESSION_KEYS = {"display": "DISPLAY", "xauthority": "XAUTHORITY", "dbus": "DBUS_SESSION_BUS_ADDRESS"}
LINUX_DRIVER = "~/.local/bin/cua-driver"      # linux-target D1: the pinned release's Linux build, user-local
# linux-target D5: the driver tells the session an assistive technology runs. With no XDG_CURRENT_DESKTOP it claims a
# screen reader (`ScreenReaderEnabled`), and GNOME then starts Orca, which spoke aloud (measured 2026-12-05). Only
# `IsEnabled`, always, whatever the desktop.
LINUX_DRIVER_ENV = {"CUA_DRIVER_RS_A11Y_ADVERTISE_MODE": "is_enabled_only"}
# linux-target D2: the logged-in desktop session's environment, read from its own process: the newest gnome-shell,
# else the newest process of this user with a DISPLAY. A profile's display/xauthority/dbus win over what is found.
LINUX_SESSION_PRELUDE = (
    'for p in $(pgrep -u "$(id -u)" -n gnome-shell) $(pgrep -u "$(id -u)" | sort -rn); do '
    '[ -r /proc/$p/environ ] && tr "\\0" "\\n" < /proc/$p/environ | grep -q "^DISPLAY=" && { '
    'eval "$(tr "\\0" "\\n" < /proc/$p/environ | grep -E "^(DISPLAY|XAUTHORITY|DBUS_SESSION_BUS_ADDRESS|XDG_CURRENT_DESKTOP)=" '
    '| sed "s/\'/\'\\\\\'\'/g; s/^\\([A-Z_]*\\)=\\(.*\\)$/export \\1=\'\\2\'/")"; break; }; done; ')


def local_os():
    return "windows" if os.name == "nt" else "macos" if sys.platform == "darwin" else sys.platform


def target_os(host, opts=None):
    """The target's OS (macos-target D2): a profile's `os:`, the controller's own for `local`, else `uname -s`
    over SSH once per host and process. Windows' cmd.exe has no `uname`, so a host that answers without it is
    Windows."""
    if host == "local":
        return local_os()
    if host in TARGET_OS:
        return TARGET_OS[host]
    try:
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", *(opts or []), host, "uname -s"], capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=30)
    except subprocess.TimeoutExpired:
        logger.warning("could not ask %s for its OS (ssh timed out); assuming Windows", host)
        return "windows"
    if r.returncode == 255:      # ssh itself failed: the driver connection will say why; do not remember a guess
        logger.warning("could not ask %s for its OS (%s); assuming Windows", host, r.stderr.strip()[:200])
        return "windows"
    name = r.stdout.strip()
    TARGET_OS[host] = {"Darwin": "macos", "Linux": "linux"}.get(name, "windows")    # linux-target
    logger.debug("target %s runs %s (uname: %r)", host, TARGET_OS[host], name or "none")   # lean-look D2
    return TARGET_OS[host]


def win_home(t):
    """A Windows target's profile folder, read as UTF-8 through base64: cmd's `echo %USERPROFILE%` comes back in the
    console's code page, and a user name with "á" decoded as U+FFFD made the driver record into a new folder of that
    wrong name, where desktape's cleanup never looked (measured 2026-11-14). Falls back to the echo."""
    r = t.sh('powershell -NoProfile -Command "[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($env:USERPROFILE))"')
    try:
        home = base64.b64decode(r.stdout.strip().splitlines()[-1]).decode("utf-8")
        if home:
            return home
    except (ValueError, IndexError) as e:
        logger.warning("the profile folder of %s was not read through PowerShell (%s); using echo", t.host, e)
    home = t.sh("echo %USERPROFILE%").stdout.strip()
    if "\ufffd" in home:
        logger.warning("the profile folder of %s has a character the console mangled: %r", t.host, home)
    return home


class Target:
    """Where the driver runs (runner-robustness D6): another machine over SSH (`user@host`), or this machine
    (`local`). On Windows, commands are cmd.exe command lines; on macOS, sh (macos-target D1). Paths are
    relative to the target user's home folder."""

    def __init__(self, host):
        self.host, self.local = host, host == "local"
        self.opts = ssh_opts(host)      # target-profiles: the profile's identity file; find-moved-target D2
        if self.local and local_os() not in OSES:
            raise SystemExit("desktape: --host local drives the driver on this machine, which must be Windows, macOS or Linux")
        self.os = target_os(host, self.opts)
        self.mac = self.os == "macos"
        self.linux = self.os == "linux"           # linux-target

    linux = False         # a test's own Target may set only `mac`

    @property
    def posix(self):
        """sh commands, / paths, $HOME: macOS and Linux (linux-target)."""
        return bool(self.mac or self.linux)

    def linux_env(self, driver_env=True):
        """linux-target D2: the shell prelude that exports the desktop session's environment (found, then the
        profile's own keys), and the driver's privacy switches."""
        sets = "".join(f"export {k}={shlex_quote(v)}; " for k, v in TARGET_SESSION.get(self.host, {}).items())
        drv = "".join(f"export {k}={v}; " for k, v in {**DRIVER_ENV, **LINUX_DRIVER_ENV}.items()) if driver_env else ""
        return LINUX_SESSION_PRELUDE + sets + drv

    def mcp(self):
        """(argv, env) that start `cua-driver mcp` speaking MCP on stdio."""
        if self.linux:                            # linux-target D1, D2
            if self.local:
                return [os.path.expanduser(LINUX_DRIVER), "mcp"], {**os.environ, **DRIVER_ENV, **LINUX_DRIVER_ENV}
            return ["ssh", "-o", "BatchMode=yes", *self.opts, self.host, self.linux_env() + f"exec {LINUX_DRIVER} mcp"], None
        if self.mac:
            if self.local:
                return [os.path.expanduser(MAC_DRIVER), "mcp"], {**os.environ, **DRIVER_ENV}
            sets = "".join(f"{k}={v} " for k, v in DRIVER_ENV.items())
            return ["ssh", "-o", "BatchMode=yes", *self.opts, self.host, sets + f"{MAC_DRIVER} mcp"], None
        if self.local:
            return [os.path.expandvars(win_exe(self.host)), "mcp", "--socket", PIPE], {**os.environ, **DRIVER_ENV}
        sets = "".join(f"set {k}={v}&& " for k, v in DRIVER_ENV.items())
        pipe = PIPES.get(self.host, PIPE)
        return ["ssh", "-o", "BatchMode=yes", *self.opts, self.host, sets + f'"{win_exe(self.host)}" mcp --socket {pipe}'], None

    def sh(self, cmd, check=False, input=None):
        kw = dict(check=check, capture_output=True, text=True, encoding="utf-8", errors="replace", input=input)
        if self.local:
            return subprocess.run(cmd, shell=True, **kw)
        return subprocess.run(["ssh", "-o", "BatchMode=yes", *self.opts, self.host, cmd], **kw)

    def home(self):
        """The target user's home folder, as the target writes it (cached per host)."""
        if self.host not in HOMES:
            if self.local:
                HOMES[self.host] = os.path.expanduser("~") if self.posix else os.environ.get("USERPROFILE", "")
            elif self.posix:
                HOMES[self.host] = self.sh("echo $HOME").stdout.strip()
            else:
                HOMES[self.host] = win_home(self)
        return HOMES[self.host]

    def mkdir(self, rel):
        """A folder under the home folder, made if missing."""
        if self.posix:
            self.sh(f'mkdir -p "$HOME/{rel}"')
        else:
            win = rel.replace("/", "\\")
            self.sh(f'if not exist "%USERPROFILE%\\{win}" mkdir "%USERPROFILE%\\{win}"')

    def path(self, rel):
        return os.path.join(os.path.expanduser("~") if self.posix else os.environ.get("USERPROFILE", ""), *rel.split("/"))

    def put(self, local_path, rel):
        if self.local:
            shutil.copyfile(local_path, self.path(rel))
        else:
            subprocess.run(["scp", "-q", *self.opts, local_path, f"{self.host}:{rel}"], check=True)

    def get(self, rel, local_path):
        if self.local:
            shutil.copyfile(self.path(rel), local_path)
        else:
            subprocess.run(["scp", "-q", *self.opts, f"{self.host}:{rel}", local_path], check=True)

    def cmd_path(self, path):
        """A Windows path for a cmd line sent over SSH: under the home folder it is written with %USERPROFILE%,
        because cmd over SSH did not find a path spelt out with a non-ASCII user name ("a rendszer nem találja a
        megadott elérési utat", measured 2026-11-14), while %USERPROFILE% works."""
        if path.isascii():              # nothing to mangle
            return path
        home = "" if self.posix or self.local else self.home()
        # a path read back from cmd (ffmpeg's, found by a probe) has the console's U+FFFD where the home has "á"
        for h in (home, re.sub(r"[^\x00-\x7f]", "\ufffd", home)) if home else ():
            if path.lower().startswith(h.lower()):
                return "%USERPROFILE%" + path[len(h):]
        return path

    def ffmpeg(self):
        """record-liveness: ffmpeg's full path on the target, or None (cached per host). macOS: Homebrew's
        ffmpeg-full (drawtext); Windows: see find_ffmpeg_win."""
        if self.host not in FFMPEGS:
            if self.linux:                        # linux-target: the distribution's ffmpeg
                found = shutil.which("ffmpeg") if self.local else \
                    (self.sh("command -v ffmpeg").stdout.strip().splitlines() or [None])[-1]
                FFMPEGS[self.host] = found or None
            elif self.mac:
                ok = os.path.exists(FFMPEG_MAC) if self.local else \
                    self.sh(f'test -x {FFMPEG_MAC} && echo yes').stdout.strip() == "yes"
                FFMPEGS[self.host] = FFMPEG_MAC if ok else None
            elif self.local:
                FFMPEGS[self.host] = find_ffmpeg_win()
            else:
                lines = [l.strip() for l in (self.sh(FFMPEG_WIN_PROBE).stdout or "").splitlines()
                         if l.strip().lower().endswith("ffmpeg.exe")]
                pkgs = sorted(l for l in lines if "\\WinGet\\Packages\\" in l)      # the newest version wins
                FFMPEGS[self.host] = pkgs[-1] if pkgs else (lines[0] if lines else None)
            logger.info("ffmpeg on %s: %s", self.host, FFMPEGS[self.host] or "none")
        return FFMPEGS[self.host]

    def size(self, path):
        """record-liveness: a file's size in bytes on the target, by its absolute path; None if it is not there."""
        if self.local:
            try:
                return os.path.getsize(path)
            except OSError:
                return None
        out = self.sh(f'stat -f %z "{path}" 2>/dev/null' if self.mac else f'stat -c %s "{path}" 2>/dev/null' if self.linux else
                      f'for %I in ("{self.cmd_path(path)}") do @echo %~zI').stdout
        out = out.strip().splitlines()[-1].strip() if out.strip() else ""
        return int(out) if out.isdigit() else None


# step-effect-check D1: every driver call has a deadline (seconds); DESKTAPE_CALL_DEADLINE scales them all.
DEADLINES = {"get_window_state": 15.0, "list_windows": 10.0, "start_recording": 30.0, "stop_recording": 10.0,
             "get_recording_state": 10.0}
ACTION_DEADLINE, PER_CHAR = 6.0, 0.03     # clicks and keys; typed text gets 30 ms more per character
CONNECT_DEADLINE = 60.0


def deadline(tool, args):
    base = DEADLINES.get(tool, ACTION_DEADLINE) + (PER_CHAR * len(args.get("text") or "") if tool == "type_text" else 0)
    return base * float(os.environ.get("DESKTAPE_CALL_DEADLINE") or 1)


class DriverGone(RuntimeError):
    """record-fail-loud: the driver connection closed under a call (the daemon exited, or its SSH session)."""


class CallBlocked(RuntimeError):
    """A driver call that passed its deadline (step-effect-check D1)."""

    def __init__(self, tool, args, waited):
        self.tool, self.args, self.waited = tool, args, waited
        super().__init__(f"blocked: {tool} did not answer within {waited:.1f} s "
                         f"(window {args.get('window_id')}, pid {args.get('pid')})")


NO_DAEMON = "no Cua Driver daemon listening"            # the driver's words when the session has none
MAC_NO_DAEMON = "daemon is not running"                 # … and on macOS
PIPE_REFUSED = "(os error 233)"                     # Windows: the daemon closed the pipe on this client (RL_SSH)
PIPE_DENIED = "(os error 5)"           # Windows: another account's daemon holds the pipe (standard-user-daemon)
FOREGROUND_REFUSED = "foreground activation failed"     # bring_to_front: raised, but Windows kept the focus
MAC_FRONT_UNVERIFIED = "was not verified as the frontmost"   # bring_to_front on macOS: raised, focus not confirmed
SETUP_DOC = {"windows": "docs/windows-setup.md section 3", "macos": "docs/macos-setup.md steps 2 and 3",
             "linux": "docs/setup-target.md, Linux"}


def start_daemon(host):
    """Start the driver daemon in the target's desktop session (driver-autostart). Windows: the same one-off
    `/it` task the OCR uses, deleted once the daemon runs. macOS: through LaunchServices, so macOS attributes it
    to CuaDriver.app and its grants (macos-target D1); `cua-driver mcp` usually starts it itself (measured)."""
    t = Target(host)
    if t.mac:
        t.sh("open -n -g -a CuaDriver --args serve", check=True)
        time.sleep(2)
        return
    if t.linux:          # linux-target D2: in the desktop session's environment, detached from this SSH session
        t.sh(t.linux_env() + f"mkdir -p ~/.cache/cua-driver && cd ~ && setsid -f {LINUX_DRIVER} serve "
             "> ~/.cache/cua-driver/serve.log 2>&1 < /dev/null", check=True)
        time.sleep(3)
        return
    t.sh('if not exist "%USERPROFILE%\\desktape" mkdir "%USERPROFILE%\\desktape"')
    t.put(os.path.join(HERE, "windows", "cua-serve.ps1"), "desktape/cua-serve.ps1")
    tr = HIDDEN + "powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File \\\"%USERPROFILE%\\desktape\\cua-serve.ps1\\\""
    if host in PIPES:
        tr += " -Pipe " + PIPES[host]
    tr += " -Version " + driver_pin(host)     # driver-054 D4: the daemon and the client are the same release
    t.sh(f'schtasks /create /tn desktape-cua /tr "{tr}" /sc once /st 23:59 /it{rl_flag(t)} /f >nul '
         f'&& schtasks /run /tn desktape-cua >nul',
         check=True)
    time.sleep(4)
    t.sh("schtasks /delete /tn desktape-cua /f >nul")


def driver_pin(host):
    """driver-054 D4: the Cua Driver version this target runs: its profile's `driver:`, else the pinned one. A
    long-running process (the panel) sees an edited targets file at its next connection."""
    path = targets_path()
    try:        # only a file this process read before: a test's own pins stay
        if DRIVER_PINS_READ[0] is not None and os.path.exists(path) and os.path.getmtime(path) != DRIVER_PINS_READ[0]:
            load_targets(path)
    except (OSError, ValueError) as e:
        logger.warning("driver pins: %s not re-read (%s); keeping the last ones", path, e)
    return TARGET_DRIVER.get(host, DRIVER_VERSION)


def win_exe(host):
    """The Windows driver executable of that version, as the target's cmd expands it."""
    return EXE_AT.format(driver_pin(host))


TREE_MAX = 5000        # driver-054 D2: a full walk, as 0.34.1 gave; 0.35.0 and later cap the tree at 250 by default


def driver_version(text):
    """`0.55.0` (or `cua-driver 0.55.0`) as a tuple of ints; None when it is not given or not a version."""
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", str(text or ""))
    return tuple(int(x) for x in m.groups()) if m else None


def lean_driver(version):
    """driver-054 D3: from 0.35.0 get_window_state leaves out `elements` and caps the tree unless asked."""
    return bool(version) and version >= (0, 35, 0)


class Cua:
    """One MCP session to cua-driver: `ssh … cua-driver mcp --socket`, or the driver itself when local.
    A target with no daemon gets one started, once (driver-autostart)."""

    def __init__(self, host, audit_path, autostart=True):
        self.audit, self.audit_path = open(audit_path, "a", encoding="utf-8"), audit_path
        self.host, self.on_blocked = host, None     # on_blocked(tool, args, waited): the status hook (D5)
        self.acts = 0          # agent-efficiency D3: calls that may change the screen, so a kept read is stale
        t = Target(host)
        self.mac, self.linux, self.last = t.mac, t.linux, {}
        try:
            if not t.posix and not t.local:
                known_pipe(host)
            try:
                self._connect(host)
            except RuntimeError as e:
                if PIPE_DENIED not in str(e) or t.posix or t.local or host in PIPES:
                    raise
                remember_pipe(host, account_pipe(host))
                logger.info("the driver pipe on %s belongs to another account's daemon; this account's own: %s",
                            host, PIPES[host])
                self._connect(host)
        except RuntimeError as e:
            refused = PIPE_REFUSED in str(e) and not t.posix and not t.local
            if NO_DAEMON not in str(e) and MAC_NO_DAEMON not in str(e) and not refused:
                raise
            if not autostart:      # booking-and-panel D6: a watcher never changes the target
                raise
            if refused:      # a daemon started by hand, unelevated: it refuses the elevated SSH client (RL_SSH)
                logger.warning("the driver daemon on %s refuses this SSH session (os error 233: started unelevated?); "
                               "restarting it with the SSH session's token", host)
                t.sh("taskkill /f /im cua-driver.exe >nul 2>nul")
            else:
                logger.warning("no driver daemon on %s (after a logout or reboot?); starting it in the desktop session",
                               host)
            start_daemon(host)
            try:
                self._connect(host)
            except RuntimeError as e2:
                raise RuntimeError(f"{e2}; start the daemon by hand: {SETUP_DOC[t.os]}") from e2
            logger.info("driver daemon started on %s", host)

    def _connect(self, host):
        argv, env = Target(host).mcp()
        self.err = tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace")
        self.p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.err, text=True,
                                  bufsize=1, env=env, encoding="utf-8", errors="replace")   # the driver speaks UTF-8; Windows' ANSI code page may not be
        self.n = 0
        self.lines = queue.Queue()             # D1: a reader thread, so a call can wait with a deadline
        threading.Thread(target=self._read, args=(self.p.stdout, self.lines), daemon=True).start()
        r = self._rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "desktape", "version": "0.1"}})
        self.version = driver_version(((r.get("result") or {}).get("serverInfo") or {}).get("version"))
        logger.debug("cua-driver on %s: version %s", host, ".".join(map(str, self.version)) if self.version else "unknown")
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    @staticmethod
    def _read(stream, lines):
        for line in stream:
            lines.put(line)
        lines.put(None)                        # end of output

    def _send(self, m):
        self.p.stdin.write(json.dumps(m) + "\n"); self.p.stdin.flush()

    def _rpc(self, method, params, timeout=CONNECT_DEADLINE):
        self.n += 1
        self._send({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params})
        end = time.time() + timeout
        while True:
            try:
                line = self.lines.get(timeout=max(0.0, end - time.time()))
            except queue.Empty:
                raise TimeoutError(f"no answer to {method} within {timeout:.0f} s: the machine, its SSH or the driver "
                                   "does not respond") from None
            if line is None:
                break
            if line.startswith("{"):
                m = json.loads(line)
                if m.get("id") == self.n:
                    return m
        try:
            self.p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            logger.warning("cua-driver closed its output but is still running (pid %s)", self.p.pid)
        self.err.seek(0)
        raise DriverGone(f"cua-driver connection closed: {self.err.read().strip()[:300]}")

    def call(self, tool, args, secret=False, timeout=None):
        if tool not in ALLOWED:
            raise PermissionError(f"tool {tool!r} is not on the allowlist")
        if tool not in READ_TOOLS:
            self.acts = getattr(self, "acts", 0) + 1      # agent-efficiency D3: counted before it may act
        t0 = time.time()
        mac = getattr(self, "mac", False)     # a test may build the object without __init__
        if mac and tool == "get_window_state" and args.get("include_accessibility_tree") is not False:
            args = {"include_screenshot": False, **args}   # macOS sends a screenshot unless told not to; a tree read needs none
        if tool == "get_window_state" and lean_driver(getattr(self, "version", None)) \
                and args.get("include_accessibility_tree") is not False and not args.get("display_only"):
            args = {"tree_format": "both", "max_elements": TREE_MAX, **args}   # driver-054 D2: what 0.34.1 returned
        if getattr(self, "session", None):    # person-cursor D1: the run's own session, which the hidden cursor belongs to
            args = {**args, "session": self.session}
        logged = {**args, **{k: "<redacted>" for k in ("text", "value") if k in args}} if secret else args
        try:
            r = self._rpc("tools/call", {"name": tool, "arguments": args}, timeout=timeout or deadline(tool, args))
        except TimeoutError:
            waited = time.time() - t0      # D1: written now, while the call still hangs, not when it returns
            self.audit.write(json.dumps({"ts": round(t0, 3), "tool": tool, "args": logged, "ok": False,
                                         "blocked": True, "ms": int(waited * 1000)}, ensure_ascii=False) + "\n")
            self.audit.flush()
            logger.error("%s did not answer within %.1f s (pid %s, window %s); opening a new driver connection",
                         tool, waited, args.get("pid"), args.get("window_id"))
            if self.on_blocked:
                self.on_blocked(tool, args, waited)
            self.reconnect()
            raise CallBlocked(tool, args, waited) from None
        except (RuntimeError, OSError) as e:     # record-fail-loud: a closed connection is audited too
            self.audit.write(json.dumps({"ts": round(t0, 3), "tool": tool, "args": logged, "ok": False,
                                         "ms": int((time.time() - t0) * 1000), "error": str(e)[:300]},
                                        ensure_ascii=False) + "\n")
            self.audit.flush()
            if isinstance(e, OSError):          # a write to the closed pipe: the same fact as a closed output
                raise DriverGone(f"cua-driver connection closed ({e})") from None
            raise
        res = r.get("result", {})
        text = "\n".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")
        ok = "error" not in r and not res.get("isError")
        entry = {"ts": round(t0, 3), "tool": tool, "args": logged, "ok": ok, "ms": int((time.time() - t0) * 1000),
                 "summary": text[:160]}
        if isinstance(res.get("structuredContent"), dict) and "effect" in res["structuredContent"]:
            entry["effect"] = res["structuredContent"]["effect"]     # newer drivers judge the action themselves
        if ok and tool in getattr(self, "summarize", ()):
            self.count_call(tool, t0, entry["ms"])                   # panel-polish D7: one line a minute
        else:
            self.audit.write(json.dumps(entry, ensure_ascii=False) + "\n")
            self.audit.flush()
        if not ok:
            raise RuntimeError(f"{tool} failed: {text[:300] or r.get('error')}")
        self.last = res                           # the whole result, for a screenshot (macos-target D4)
        sc = res.get("structuredContent") or {}
        if mac and tool == "get_window_state":
            text = mac_tree(sc.get("tree_markdown") or text)     # macos-target D3: the Windows vocabulary
            for e in sc.get("elements") or []:
                mac_element(e)
            text = mac_values(text, sc.get("elements") or [])
        if getattr(self, "linux", False) and tool == "get_window_state":
            text = linux_tree(sc.get("tree_markdown") or text)      # linux-target D3: the Windows vocabulary
            for e in sc.get("elements") or []:
                linux_element(e)
        if tool == "get_window_state":
            text = mark_passwords(text, sc.get("elements") or [])
        return sc, text

    def reconnect(self):
        """Drop a connection whose call hangs (the driver keeps serving other connections) and open a new one."""
        old = self.p
        try:
            old.stdin.close()
        except OSError as e:
            logger.warning("closing the hung driver connection (pid %s): %s", old.pid, e)
        old.terminate()
        self.err.close()
        self._connect(self.host)
        logger.info("new driver connection to %s (the hung one, pid %s, was terminated)", self.host, old.pid)
        if getattr(self, "session", None):    # person-cursor D1: an ended session's label cannot be reused
            self.hide_agent_cursor()

    def hide_agent_cursor(self):
        """person-cursor D1: a fresh session label for every later call, and that session's agent cursor hidden."""
        self.session = f"desktape-{os.getpid()}-{int(time.time() * 1000)}"
        self.call("set_agent_cursor_enabled", {"enabled": False})
        logger.info("agent cursor hidden for session %s on %s", self.session, self.host)

    def count_call(self, tool, t0, ms):
        """panel-polish D7: successful calls of a `summarize` tool are counted, and written once a minute."""
        sums = self.__dict__.setdefault("sums", {})
        s = sums.setdefault(tool, {"ts": t0, "calls": 0, "ms": 0, "ms_max": 0})
        s["calls"] += 1; s["ms"] += ms; s["ms_max"] = max(s["ms_max"], ms)
        if t0 - s["ts"] >= 60:
            self.flush_counts(tool)

    def flush_counts(self, only=None):
        for tool, s in list(getattr(self, "sums", {}).items()):
            if only and tool != only or not s["calls"]:
                continue
            self.audit.write(json.dumps({"ts": round(s["ts"], 3), "tool": tool, "ok": True, "calls": s["calls"],
                                         "ms_avg": round(s["ms"] / s["calls"]), "ms_max": s["ms_max"],
                                         "summary": f"summary of {s['calls']} calls"}) + "\n")
            self.audit.flush()
            del self.sums[tool]

    def alive(self):
        """record-fail-loud: False once the driver connection's process has ended (the daemon or SSH went away)."""
        p = getattr(self, "p", None)
        return p is None or p.poll() is None

    def revive(self):
        """record-fail-loud: drop a closed connection and open a new one, starting the daemon when none runs."""
        self._drop()
        self.flush_counts()
        self.audit.close()
        keep = {k: getattr(self, k) for k in ("on_blocked", "summarize", "acts") if hasattr(self, k)}
        time.sleep(2)          # a daemon another command is starting at this moment gets the chance to listen
        type(self).__init__(self, self.host, self.audit_path)
        self.__dict__.update(keep)
        logger.info("new driver connection to %s after the old one closed", self.host)
        if getattr(self, "session", None):    # person-cursor D1: the new connection's session hides its cursor too
            self.hide_agent_cursor()

    def _drop(self):
        try:
            self.p.stdin.close()
        except OSError as e:
            logger.warning("closing the driver connection to %s (pid %s): %s", self.host, self.p.pid, e)
        self.p.terminate()
        self.err.close()

    def close(self):
        self.flush_counts()
        self._drop()
        self.audit.close()


# ---- one driver session per target (box-lock) ---------------------------------------------------

LEASE = 180.0         # seconds a holder keeps the target after its command ends (box-lock D2)
LOCK_WAIT = 60.0      # seconds a second session waits before it stops (box-lock D3)
BOOK_MAX = 4 * 3600.0         # booking-and-panel D3: the longest booking
BOOK_AHEAD = 7 * 86400.0      # how far ahead a booking may start
BOOK_WARN = 15 * 60.0         # D2 rule 5: a command this close to another project's booking is warned
BOOK_IDLE = 5 * 60.0          # booking-handover D2, fast-box-use D4: an active booking unused this long yields
BOOK_NOSHOW = 10 * 60.0       # fast-box-use D4: a booking never used this long after its start is removed
WAIT_FRESH = 30 * 60.0        # booking-handover D3: a project refused this recently is still "waiting"
QUEUE_MAX = 60 * 60.0         # fast-box-use D5: how long a command waits in line by default
ACTIVITY_MAX = 1 << 20        # D4: activity.jsonl is cut to its last ACTIVITY_KEEP lines past this size
ACTIVITY_KEEP = 2000


class TargetBusy(RuntimeError):
    """Another session holds the target (box-lock D3)."""


def lock_dir():
    base = os.environ.get("LOCALAPPDATA") if os.name == "nt" else \
        (os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"))
    return os.path.join(base, "desktape", "locks")


def pid_alive(pid):
    """Is this process still running? On Windows os.kill would terminate it, so ask the kernel instead."""
    if not pid:
        return False
    if os.name == "nt":
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, int(pid))          # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        k.GetExitCodeProcess(h, ctypes.byref(code)); k.CloseHandle(h)
        return code.value == 259                             # STILL_ACTIVE
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def describe_lock(cur):
    """`project (command, since 10:27:25, running as pid N)`, or `…, lease until …` once it ended."""
    hm = lambda t: time.strftime("%H:%M:%S", time.localtime(t or 0))
    state = (f"running as pid {cur['pid']}" + (", exclusive" if cur.get("exclusive") else "") if cur.get("pid")
             else f"lease until {hm(cur.get('until'))}")
    return f"{cur.get('label') or cur.get('holder')} ({cur.get('command')}, since {hm(cur.get('since'))}, {state})"


def when(t, now=None):
    """`14:00`, or `2026-11-08 14:00` when not today."""
    now = now or time.time()
    same = time.strftime("%Y-%m-%d", time.localtime(t)) == time.strftime("%Y-%m-%d", time.localtime(now))
    return time.strftime("%H:%M" if same else "%Y-%m-%d %H:%M", time.localtime(t))


def describe_booking(b, now=None):
    """`some-project, 14:00–14:45 (end-to-end suite; booking a3f9c1)`."""
    note = (f"{b['note']}; " if b.get("note") else "") + ("hold; " if b.get("hold") else "")
    return f"{b.get('label')}, {when(b['from'], now)}–{when(b['until'], now)} ({note}booking {b.get('id')})"


def booking_idle(b, now):
    """booking-handover D2: seconds since an active booking's project last used the target (0 before it starts)."""
    return max(0.0, now - max(b["from"], b.get("used") or 0))


def booking_waiters(b, now):
    """booking-handover D3: {project: since} of the projects refused by this booking in the last 30 minutes."""
    return {k: v for k, v in (b.get("waiting") or {}).items() if now - v.get("last", v["since"]) < WAIT_FRESH}


def describe_block(x, now=None):
    """What keeps a session out: another session's lock, or another project's booking (booking-and-panel D2)."""
    if x.get("booking"):
        b = x["booking"]
        note = f"{b['note']}; " if b.get("note") else ""
        return f"booked by {b.get('label')} until {when(b['until'], now)} ({note}booking {b.get('id')})"
    if x.get("queued"):                  # fast-box-use D5
        w = x["queued"]
        return f"free, but {w.get('label')} waits in line first (since {when(w['since'], now)})"
    return f"held by {describe_lock(x)}"


def parse_duration(text):
    """`45m`, `2h`, `1h30m`, `90s` or a bare number of minutes, in seconds (booking-and-panel D3)."""
    s = str(text).strip().lower().replace(" ", "")
    if re.fullmatch(r"\d+(\.\d+)?", s):
        return float(s) * 60
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m(?:in)?)?(?:(\d+)s)?", s)
    if not s or not m or not any(m.groups()):
        raise ValueError(f"not a duration: {text!r} (examples: 45m, 2h, 1h30m)")
    h, mi, se = (int(g or 0) for g in m.groups())
    return float(h * 3600 + mi * 60 + se)


def parse_at(text, now=None):
    """`now`, `+30m`, `HH:MM` (today) or `YYYY-MM-DD HH:MM`, local time, as an epoch (booking-and-panel D3)."""
    now = now or time.time()
    s = (text or "now").strip()
    if s.lower() == "now":
        return now
    if s.startswith("+"):
        return now + parse_duration(s[1:])
    for fmt in ("%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M"):
        try:
            t = time.strptime(s, fmt)
        except ValueError:
            continue
        if fmt == "%H:%M":
            day = time.localtime(now)
            t = time.struct_time((day.tm_year, day.tm_mon, day.tm_mday, t.tm_hour, t.tm_min, 0, 0, 0, -1))
        return time.mktime(t)
    raise ValueError(f"not a start time: {text!r} (examples: now, +30m, 14:00, 2026-11-08 14:00)")


class BoxLock:
    """The lock file of one target on this controller (box-lock D1). The holder is the agent's session
    (D2): DESKTAPE_HOLDER, else CLAUDE_CODE_SESSION_ID, else this process, which then keeps no lease."""

    def __init__(self, host, directory=None, alive=pid_alive, now=time.time, exclusive=False):
        self.dir, self.host, self.alive, self.now = directory or lock_dir(), host, alive, now
        self.exclusive = exclusive      # exclusive-act D2: no other process of this holder while this one runs
        key = TARGET_MACHINE.get(host, host)     # linux-target D4: targets that are one machine share one lock
        self.path = os.path.join(self.dir, re.sub(r"[^\w.@-]+", "_", key) + ".json")
        self.mutex = self.path[:-len(".json")] + ".mutex"
        self.bookings_path = self.path[:-len(".json")] + ".bookings.json"     # booking-and-panel D1
        self.queue_path = self.path[:-len(".json")] + ".queue.json"           # fast-box-use D5
        self.activity_path = os.path.join(self.dir, "activity.jsonl")         # D4
        h = os.environ.get("DESKTAPE_HOLDER") or os.environ.get("CLAUDE_CODE_SESSION_ID")
        self.holder, self.keeps = (h, True) if h else (f"pid{os.getpid()}", False)
        self.label = os.environ.get("DESKTAPE_LABEL") or os.path.basename(os.getcwd())

    def _under_mutex(self, fn):
        os.makedirs(self.dir, exist_ok=True)
        end = time.time() + 5
        while True:
            try:
                os.close(os.open(self.mutex, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                break
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(self.mutex) > 10:
                        logger.warning("removing a leftover lock mutex %s", self.mutex)
                        os.remove(self.mutex)
                        continue
                except FileNotFoundError:
                    continue
                if time.time() > end:
                    raise TargetBusy(f"the lock mutex {self.mutex} stays taken")
                time.sleep(0.05)
        try:
            return fn()
        finally:
            try:
                os.remove(self.mutex)
            except FileNotFoundError:
                logger.warning("lock mutex %s was already gone", self.mutex)

    def read(self):
        try:
            return json.load(open(self.path, encoding="utf-8"))
        except FileNotFoundError:
            return None
        except ValueError:
            logger.warning("unreadable lock file %s: treating %s as free", self.path, self.host)
            return None

    def _write(self, cur):
        json.dump(cur, open(self.path, "w", encoding="utf-8"))

    def held_by(self, cur):
        """The lock that keeps this holder out, or None: free, ours, or a holder gone with its lease over."""
        if not cur or cur.get("holder") == self.holder:
            return None
        if self.alive(cur.get("pid")) or (cur.get("until") or 0) > self.now():
            return cur
        return None

    def blocker(self, cur, bookings):
        """What keeps this session out (booking-and-panel D2), or None: 1. another session's running command;
        2. another project's active booking; 3. another session's lease, unless this project's own booking beats a
        lease of another project; 4. otherwise the target is free (or ours)."""
        if cur and cur.get("holder") == self.holder:
            pid = cur.get("pid")
            # exclusive-act D2: the same session waits for its own exclusive command, and an exclusive command
            # waits for the session's running one; a dead pid never blocks
            if pid and pid != os.getpid() and (cur.get("exclusive") or self.exclusive) and self.alive(pid):
                return cur
            cur = None
        if cur and self.alive(cur.get("pid")):
            return cur
        now = self.now()
        active = [b for b in bookings if b["from"] <= now < b["until"]]
        theirs = next((b for b in active if b.get("label") != self.label
                       and (b.get("hold") or booking_idle(b, now) < BOOK_IDLE)), None)    # booking-hold D1
        if theirs:
            return {"booking": theirs}
        if cur and (cur.get("until") or 0) > now:
            if any(b.get("label") == self.label for b in active) and cur.get("label") != self.label:
                logger.info("%s: this project's booking beats the lease of %s", self.host, describe_lock(cur))
                return None
            return cur
        return None

    def lease_only(self, x):
        """panel-polish D3: another session's lease with no live process and no booking: a person may take it."""
        return bool(x) and not x.get("booking") and not self.alive(x.get("pid"))

    def try_acquire(self, command, take_lease=False):
        def take():
            cur = self.read()
            other = self.blocker(cur, self.read_bookings())
            took = None
            if other and take_lease and self.lease_only(other):
                took = {k: v for k, v in other.items() if k != "took_from"}     # given back on unlock (D3)
                logger.info("%s: %s takes over the lease of %s", self.host, self.label, describe_lock(other))
                other = None
            if other:
                return other
            mine = cur and cur.get("holder") == self.holder
            line = self._live_queue()
            if line and not mine and line[0]["holder"] != self.holder and not self.own_booking_active():
                return {"queued": line[0]}           # fast-box-use D5: the first waiter goes first
            if any(w["holder"] == self.holder for w in line):
                self._write_queue([w for w in line if w["holder"] != self.holder])
            if cur and not mine:
                logger.info("taking %s over from %s: its process is gone and its lease is %s",
                            self.host, describe_lock(cur), "over" if (cur.get("until") or 0) <= self.now()
                            else "beaten by this project's booking")
            t = self.now()
            new = {"holder": self.holder, "label": self.label, "pid": os.getpid(), "command": command,
                   "since": cur["since"] if mine else t, "until": t + (LEASE if self.keeps else 0)}
            if mine:            # step-effect-check D5: the session's status outlives its commands
                new.update({k: cur[k] for k in STATUS_FIELDS if k in cur})
            if self.exclusive:
                new["exclusive"] = True
            if took or (mine and cur.get("took_from")):
                new["took_from"] = took or cur["took_from"]
            self._write(new)
            self._touch_bookings(command)
            return None
        return self._under_mutex(take)

    def _touch_bookings(self, command=None):
        """booking-handover D2: this project's active booking was used now; another project's idle one yielded.
        Called under the mutex."""
        now, items, changed = self.now(), self.read_bookings(), False
        for b in list(items):
            if not b["from"] <= now < b["until"]:
                continue
            if b.get("label") == self.label:
                b["used"], changed = now, True
            elif b.get("hold"):                  # booking-hold D1: nobody uses a held target; it neither yields nor lapses
                continue
            elif command is not None and not b.get("used") and now - b["from"] >= BOOK_NOSHOW:
                logger.warning("%s: the booking of %s was not used in its first %d min; removed as a no-show",
                               self.host, describe_booking(b, now), BOOK_NOSHOW // 60)
                self.log("noshow", id=b.get("id"), owner=b.get("label"), note=b.get("note"), command=command)
                items.remove(b)
                changed = True
            elif command is not None and booking_idle(b, now) >= BOOK_IDLE:
                logger.warning("%s: the booking of %s has not been used for %d min; it yields to %s for %r",
                               self.host, describe_booking(b, now), booking_idle(b, now) // 60, self.label, command)
                self.log("yield", id=b.get("id"), owner=b.get("label"), idle=round(booking_idle(b, now)), command=command)
        if changed:
            self._write_bookings(items)

    def note_waiting(self, booking):
        """booking-handover D3: this project was refused by another project's booking; its holder is told."""
        def put():
            items, now = self.read_bookings(), self.now()
            b = next((x for x in items if x.get("id") == booking.get("id")), None)
            if b is None:
                return
            w = b.setdefault("waiting", {})
            w[self.label] = {"since": w.get(self.label, {}).get("since", now), "last": now}
            self._write_bookings(items)
        try:
            self._under_mutex(put)
        except Exception as e:
            logger.warning("%s: could not record that %s waits: %s", self.host, self.label, e)

    def acquire(self, command, wait=LOCK_WAIT, queue=None):
        """Take the target, waiting up to `wait` s; with `queue` (seconds), wait that long in the target's line of
        waiters instead (fast-box-use D5)."""
        if queue:
            wait = queue
        end, told, place = time.time() + wait, False, None
        try:
            while True:
                other = self.try_acquire(command)
                if not other:
                    logger.debug("lock on %s taken by %s (pid %s) for %r", self.host, self.label, os.getpid(), command)
                    self.warn_next_booking()
                    return
                if not told:
                    if other.get("booking"):         # booking-handover D3: also when it gives up at once
                        self.note_waiting(other["booking"])
                    if time.time() < end:
                        logger.info("%s is %s; waiting up to %d s%s", self.host, describe_block(other), wait,
                                    " in line" if queue else "")
                    told = True
                if queue:
                    now_place = self.queue_join()
                    if now_place != place:
                        logger.info("%s: %s is number %d in line", self.host, self.label, now_place)
                        place = now_place
                if time.time() >= end:
                    raise TargetBusy(f"{self.host} is {describe_block(other)}; try again later")
                time.sleep(2.0)
        except BaseException:
            if queue:
                self.queue_leave()
            raise

    # ---- the line of waiters (fast-box-use D5) ----

    def _read_queue(self):
        try:
            items = json.load(open(self.queue_path, encoding="utf-8"))
        except FileNotFoundError:
            return []
        except ValueError:
            logger.warning("unreadable queue file %s: treating the line as empty", self.queue_path)
            return []
        return [w for w in items if isinstance(w, dict) and w.get("holder")]

    def _live_queue(self):
        """The waiters whose process still runs, first come first. Called under the mutex; drops the dead."""
        items = self._read_queue()
        live = [w for w in items if self.alive(w.get("pid"))]
        if len(live) != len(items):
            gone = [w.get("label") for w in items if w not in live]
            logger.info("%s: dropped %d waiter(s) whose process is gone from the line: %s", self.host,
                        len(items) - len(live), ", ".join(map(str, gone)))
            self._write_queue(live)
        return live

    def _write_queue(self, items):
        if items:
            json.dump(items, open(self.queue_path, "w", encoding="utf-8"), ensure_ascii=False)
        elif os.path.exists(self.queue_path):
            os.remove(self.queue_path)

    def queue_join(self):
        """Join the line once; returns this session's place in it (1 = next)."""
        def put():
            line = self._live_queue()
            if not any(w["holder"] == self.holder for w in line):
                line.append({"holder": self.holder, "label": self.label, "pid": os.getpid(), "since": self.now()})
                self._write_queue(line)
            return 1 + next(i for i, w in enumerate(line) if w["holder"] == self.holder)
        return self._under_mutex(put)

    def queue_leave(self):
        def drop():
            line = self._read_queue()
            if any(w["holder"] == self.holder for w in line):
                self._write_queue([w for w in line if w["holder"] != self.holder])
        try:
            self._under_mutex(drop)
        except Exception as e:
            logger.warning("%s: could not leave the line: %s", self.host, e)

    def own_booking_active(self):
        now = self.now()
        return any(b.get("label") == self.label and b["from"] <= now < b["until"] for b in self.read_bookings())

    def warn_next_booking(self):
        """D2 rule 5: another project's booking starts soon; the command runs, but is told. booking-handover D3:
        and this project's own active booking is told who waits for the target."""
        now = self.now()
        for b in self.read_bookings():
            if b.get("label") == self.label and b["from"] <= now < b["until"]:
                for who, w in booking_waiters(b, now).items():
                    logger.warning("%s: %s has been waiting for this target since %s; `desktape.py handover --to %s` "
                                   "gives your booking %s over", self.host, who, when(w["since"], now), who, b.get("id"))
        soon = [b for b in self.read_bookings() if b.get("label") != self.label and now < b["from"] <= now + BOOK_WARN]
        if soon:
            b = min(soon, key=lambda b: b["from"])
            logger.warning("%s is booked by %s from %s (in %d min): finish before then", self.host, b.get("label"),
                           when(b["from"], now), round((b["from"] - now) / 60))

    # ---- bookings (booking-and-panel D1, D3) ----

    def read_bookings(self):
        """The bookings that have not ended, earliest first."""
        try:
            items = json.load(open(self.bookings_path, encoding="utf-8"))
        except FileNotFoundError:
            return []
        except ValueError:
            logger.warning("unreadable bookings file %s: treating %s as unbooked", self.bookings_path, self.host)
            return []
        now = self.now()
        return sorted((b for b in items if isinstance(b, dict) and (b.get("until") or 0) > now),
                      key=lambda b: b["from"])

    def _write_bookings(self, items):
        if items:
            json.dump(sorted(items, key=lambda b: b["from"]), open(self.bookings_path, "w", encoding="utf-8"),
                      ensure_ascii=False)
        elif os.path.exists(self.bookings_path):
            os.remove(self.bookings_path)

    def book(self, start, length, note=None, hold=False):
        """Book [start, start+length) for this project. Returns (booking, None) or (None, why not). booking-hold D1-D2:
        `hold` is for a target that nobody may use, e.g. switched off: it never yields or lapses as unused, and it is
        refused while another session holds the target now."""
        now = self.now()
        if length <= 0:
            return None, "the booking needs a length (--for 45m)"
        if length > BOOK_MAX:
            return None, f"a booking is at most {BOOK_MAX / 3600:.0f} h"
        if start < now - 60:
            return None, f"the start {when(start, now)} is in the past"
        if start > now + BOOK_AHEAD:
            return None, f"a booking starts at most {BOOK_AHEAD / 86400:.0f} days ahead"
        start, end = max(start, now), start + length

        def put():
            items = self.read_bookings()
            other = self.held_by(self.read()) if hold and start <= now else None
            if other:
                return None, f"it is in use now: {describe_lock(other)}"
            for b in items:
                if b.get("label") != self.label and b["from"] < end and start < b["until"]:
                    return None, f"overlaps the booking of {describe_booking(b, now)}"
            own = [b for b in items if b.get("label") == self.label and b["from"] <= end and start <= b["until"]]
            lo, hi = min([start] + [b["from"] for b in own]), max([end] + [b["until"] for b in own])
            if hi - lo > BOOK_MAX:
                return None, (f"with this project's booking {describe_booking(own[0], now)} it would last "
                              f"{(hi - lo) / 3600:.1f} h; a booking is at most {BOOK_MAX / 3600:.0f} h")
            new = {"id": own[0]["id"] if own else "%06x" % random.getrandbits(24), "label": self.label,
                   "holder": self.holder, "from": lo, "until": hi,
                   "note": note or next((b.get("note") for b in own if b.get("note")), None), "created": now}
            if hold or any(b.get("hold") for b in own):
                new["hold"] = True
            self._write_bookings([b for b in items if b not in own] + [new])
            logger.info("%s booked by %s: %s%s", self.host, self.label, describe_booking(new, now),
                        " (extended)" if own else "")
            return new, None
        made, why = self._under_mutex(put)
        if made:
            self.log("book", id=made["id"], at=made["from"], until=made["until"], note=made.get("note"))
        return made, why

    def own_booking_id(self):
        """booking-handover D4: the id of this project's only booking on the target, or (None, why not)."""
        own = [b for b in self.read_bookings() if b.get("label") == self.label]
        if len(own) == 1:
            return own[0]["id"], None
        if not own:
            return None, f"{self.label} has no booking on {self.host}"
        return None, f"{self.label} has {len(own)} bookings on {self.host}; name one: " + ", ".join(b["id"] for b in own)

    def handover(self, booking_id, to_label, force=False):
        """booking-handover D1: give a booking to another project in one write, with no gap between. Returns
        (booking, None) or (None, why not)."""
        if not to_label or to_label == self.label:
            return None, "handover needs another project's name (--to PROJECT)"

        def give():
            items, now = self.read_bookings(), self.now()
            b = next((b for b in items if b.get("id") == booking_id), None)
            if not b:
                return None, f"no booking {booking_id} on {self.host}"
            if b.get("label") != self.label and not force:
                return None, f"booking {booking_id} belongs to {b.get('label')}; only that project hands it over"
            for x in items:
                if x is not b and x.get("label") == to_label and x["from"] < b["until"] and b["from"] < x["until"]:
                    return None, f"{to_label} already has an overlapping booking {x['id']}; it books on from there"
            old = b.get("label")
            b.update(label=to_label, holder=None, used=now, handed_by=old)
            (b.get("waiting") or {}).pop(to_label, None)
            self._write_bookings(items)
            return dict(b), None
        made, why = self._under_mutex(give)
        if made:
            logger.info("%s: booking %s handed over from %s to %s", self.host, booking_id, made["handed_by"], to_label)
            self.log("handover", id=booking_id, to=to_label, owner=made["handed_by"])
        return made, why

    def unbook(self, booking_id, force=False):
        """Remove a booking of this project, or any with force. Returns None when done, else why not."""
        if not booking_id:                   # booking-handover D4: this project's only booking on the target
            booking_id, why = self.own_booking_id()
            if why:
                return why

        def drop():
            items = self.read_bookings()
            b = next((b for b in items if b.get("id") == booking_id), None)
            if not b:
                return f"no booking {booking_id} on {self.host}", None
            if b.get("label") != self.label and not force:
                return (f"booking {booking_id} belongs to {b.get('label')}; only that project removes it "
                        "(a person clearing a stale one: --force)"), None
            if b.get("label") != self.label:
                logger.warning("%s: booking of %s removed by %s with --force", self.host, describe_booking(b), self.label)
            self._write_bookings([x for x in items if x is not b])
            return None, b
        why, gone = self._under_mutex(drop)
        if gone:
            self.log("unbook", id=booking_id, owner=gone.get("label"), force=bool(force and gone.get("label") != self.label))
        return why

    # ---- the activity log (booking-and-panel D4) ----

    def log(self, event, **fields):
        line = json.dumps({"at": round(self.now(), 3), "event": event, "target": self.host, "label": self.label,
                           "holder": self.holder, **fields}, ensure_ascii=False) + "\n"
        try:
            os.makedirs(self.dir, exist_ok=True)
            with open(self.activity_path, "a", encoding="utf-8") as f:
                f.write(line)
            if os.path.getsize(self.activity_path) > ACTIVITY_MAX:
                keep = open(self.activity_path, encoding="utf-8").readlines()[-ACTIVITY_KEEP:]
                tmp = self.activity_path + ".tmp"
                open(tmp, "w", encoding="utf-8").writelines(keep)
                os.replace(tmp, self.activity_path)
                logger.info("activity log %s cut to its last %d lines", self.activity_path, len(keep))
        except OSError as e:
            logger.warning("activity line not written to %s: %s", self.activity_path, e)

    def release(self):
        """End of a command: an agent session keeps a lease for its next step; a bare process lets go."""
        def give():
            cur = self.read()
            if not cur or cur.get("holder") != self.holder:
                logger.warning("lock on %s is not ours any more at release: %s", self.host, cur and describe_lock(cur))
                return
            if self.keeps:
                cur.update(pid=None, until=self.now() + LEASE)
                cur.pop("exclusive", None)          # exclusive-act D2: it ends with the process
                self._write(cur)
            else:
                os.remove(self.path)
            self._touch_bookings()
        self._under_mutex(give)

    def status(self, **fields):
        """Update this session's status in the lock file (step-effect-check D5). Returns the state it had."""
        def put():
            cur = self.read()
            if not cur or cur.get("holder") != self.holder:
                logger.warning("status of %s not written: the lock is not ours (%s)", self.host, cur and describe_lock(cur))
                return None
            prev = cur.get("state")
            cur.update(fields, updated=self.now())
            self._write(cur)
            logger.debug("status of %s: %s -> %s", self.host, prev, cur.get("state"))
            return prev
        return self._under_mutex(put)

    def unlock(self):
        """Give back our own lock now. Returns None when done, else why not."""
        def drop():
            cur = self.read()
            if not cur:
                return "not held"
            if cur.get("holder") != self.holder:
                return f"held by another session, {describe_lock(cur)}; only the holder can unlock"
            if cur.get("took_from") and cur["took_from"].get("label") == cur.get("label"):
                # focus-window-id: the project's own earlier, dead lease; handing it back would only lock us out
                logger.info("lock on %s given back by %s; its own earlier lease is dropped too", self.host, self.label)
            elif cur.get("took_from"):        # panel-polish D3: the session whose lease was taken gets it back
                back = {**cur["took_from"], "pid": None, "until": self.now() + LEASE}
                self._write(back)
                logger.info("lock on %s given back by %s to %s, lease renewed", self.host, self.label,
                            describe_lock(back))
                return None
            os.remove(self.path)
            logger.info("lock on %s given back by %s", self.host, self.label)
            return None
        return self._under_mutex(drop)


STATUS_FIELDS = ("state", "step", "last_ok_at", "strikes", "error", "history", "stuck", "updated")
OFFSCREEN_SCROLLS = 6   # click-offscreen D1: scrolls toward a web element outside the window before giving up
STRIKES = 3             # step-effect-check D4: failed steps in a row before `act` stops


def alert(text):
    """Run DESKTAPE_ALERT_CMD with the alert text (D6): in $DESKTAPE_ALERT and on stdin, at most 10 s."""
    cmd = os.environ.get("DESKTAPE_ALERT_CMD")
    if not cmd:
        logger.info("no DESKTAPE_ALERT_CMD; alert only logged: %s", text)
        return
    try:
        r = subprocess.run(cmd, shell=True, input=text, text=True, capture_output=True, timeout=10,
                           env={**os.environ, "DESKTAPE_ALERT": text})
        if r.returncode:
            logger.warning("alert command exited %s: %s", r.returncode, (r.stderr or r.stdout).strip()[:200])
        else:
            logger.info("alert sent: %s", text)
    except (subprocess.TimeoutExpired, OSError) as e:
        logger.warning("alert command failed: %s", e)


def stuck_report(path, host, history, last_ok_at, tree_text, ignore=None):
    """runs/<stamp>/stuck.md (D4): the failed steps, how long since the last good one, the window."""
    kept, _ = apply_ignore(tree_text.splitlines(), ignore)
    since = f"{time.time() - last_ok_at:.0f} s ago" if last_ok_at else "not in this session"
    body = [f"# Stuck on {host}", "", f"{len(history)} failed steps in a row; the last good step was {since}.",
            "`act` refuses to act until a `look`. Look at the window, then change the step or the map.", "",
            "## The failed steps", ""]
    body += [f"- {time.strftime('%H:%M:%S', time.localtime(h['at']))} `{h['step']}`: {h['error']}" for h in history]
    body += ["", "## The window's elements", "", "```", *compact(kept), "```", ""]
    open(path, "w", encoding="utf-8").write("\n".join(body))
    return path


def strike(lk, host, step, err, run_dir, tree_text, ignore=None):
    """Count a failed step (D4) and write the status (D5); at STRIKES, write stuck.md and alert (D6)."""
    cur = lk.read() or {}
    history = (cur.get("history") or [])[-(STRIKES - 1):] + [{"step": step, "error": str(err)[:300], "at": time.time()}]
    n = (cur.get("strikes") or 0) + 1
    fields = {"state": "blocked" if isinstance(err, CallBlocked) else "failed", "step": step, "strikes": n,
              "error": str(err)[:300], "history": history}
    if n >= STRIKES:
        fields.update(state="stuck", stuck=stuck_report(os.path.join(run_dir, "stuck.md"), host, history,
                                                       cur.get("last_ok_at"), tree_text, ignore))
    prev = lk.status(**fields)
    logger.warning("strike %d/%d on %s: %s", n, STRIKES, host, str(err)[:200])
    if fields["state"] in ("stuck", "blocked") and (prev != fields["state"] or fields["state"] == "stuck"):
        alert(f"desktape {host}: {fields['state']} ({lk.label}, strike {n}/{STRIKES}) at `{step}`: {str(err)[:200]}"
              + (f" | report: {fields['stuck']}" if fields.get("stuck") else ""))
    return fields


def passed(lk, step):
    lk.status(state="ok", step=step, strikes=0, error=None, history=[], stuck=None, last_ok_at=time.time())


@contextlib.contextmanager
def box_lock(host, command, exclusive=False, queue=None):
    lk = BoxLock(host, exclusive=exclusive)
    lk.acquire(command, queue=queue)
    t0, err = time.time(), None
    try:
        yield lk
    except BaseException as e:
        err = f"{type(e).__name__}: {e}"[:300] if str(e) else type(e).__name__
        raise
    finally:
        cur = lk.read() or {}
        state = cur.get("state")
        if err is None and state in ("failed", "blocked", "stuck") and (cur.get("updated") or 0) >= t0:
            err = cur.get("error")      # agent-efficiency D4: a step that failed by its exit code, written this time
        lk.release()
        lk.log("end", command=command, start=round(t0, 3), seconds=round(time.time() - t0, 1), state=state,
               error=err)          # booking-and-panel D4


# ---- the app map (design D3) -------------------------------------------------------------------

def load_map(name):
    """A map by file name (maps/<name>.yaml) or path; None for no map."""
    if not name:
        return None
    path = name if os.path.exists(name) else os.path.join(HERE, "maps", f"{name}.yaml")
    return yaml.safe_load(open(path, encoding="utf-8"))


def on_screen_table(tables, elements, bounds):
    """Of the tables that fit, the one whose rows are on screen. A program may keep a closed list's grid in its
    tree with its rows at negative screen points (measured: an accounting program, after a list was opened and closed), and the
    tree text alone cannot tell the two apart; with none on screen, the first one, as before."""
    if len(tables) < 2:
        return tables[0] if tables else None
    shown = {e.get("element_index") for e in first_grid_rows(elements, bounds)} | \
            {e.get("element_index") for e in elements if e.get("role") == "ListItem" and e.get("frame")
             and bounds.get("x", 0) <= e["frame"]["x"] and bounds.get("y", 0) <= e["frame"]["y"]}
    return next((t for t in tables if shown & set(t.get("row_index", []))), tables[0])


def first_grid_rows(elements, bounds):
    """The on-screen rows of the first grid in the tree. A program may keep a hidden grid's rows at negative
    screen points (measured: a closed list's rows at (-1910, -434)), and a second grid below the first one
    (a detail pane) has rows of its own: a scroll aimed at either never moves the grid being read."""
    bx, by = bounds.get("x", 0), bounds.get("y", 0)
    bw, bh = bounds.get("width", 10 ** 6), bounds.get("height", 10 ** 6)
    seen = [e for e in elements if e.get("role") == "ListItem" and e.get("frame")
            and bx <= e["frame"]["x"] < bx + bw and by <= e["frame"]["y"] < by + bh]
    run = seen[:1]
    for e in seen[1:]:
        f, g = run[-1]["frame"], e["frame"]
        if g["x"] != f["x"] or g["w"] != f["w"] or not 0 < g["y"] - f["y"] <= 2 * f["h"]:
            break                       # another grid (other column, other width, or a gap) begins
        run.append(e)
    return run


def resolve(step, amap):
    """Expand `@name` selectors from the map. Returns (step, the map entry name or None).
    Raises KeyError for a name the map lacks, so a misspelt tape fails before any tool call."""
    kind, arg = next(iter(step.items()))
    if kind == "redact":
        return {kind: boxes(arg, "step redact")}, None
    step, arg = scalars(kind, step, arg)
    at = arg.get("at") if kind in ("key", "type") and isinstance(arg, dict) else None
    if isinstance(at, dict) and isinstance(at.get("from"), str) and at["from"].startswith("@"):   # form-replay D2
        name = at["from"][1:]
        if amap is None or name not in amap.get("elements", {}):
            raise KeyError(f"step {kind}: at.from {at['from']} is not in the tape's map")
        return {kind: {**arg, "at": {**at, "from": dict(amap["elements"][name])}}}, None
    if kind in MAP_KINDS and isinstance(arg, str) and arg.startswith("@"):   # `type: "@gmail.com"` is text
        name = arg[1:]
        if amap is None:
            raise KeyError(f"step {kind}: {arg} needs a map, and the tape names none")
        if kind == "focus" and name == "window":
            return {kind: amap["window"]}, name
        if name not in amap.get("elements", {}):
            raise KeyError(f"step {kind}: {arg} is not in map {amap.get('app')!r}")
        return {kind: dict(amap["elements"][name])}, name
    return step, None


MAP_KINDS = ("click", "expect", "absent", "focus", "set")


def scalars(kind, step, arg):
    """A YAML number where a text belongs (`click: 7`, `expect: {text: 2026}`) becomes that text. Typed text
    must be quoted: YAML reads `type: 0123` as 83, and the runner cannot know what was meant."""
    num = lambda x: isinstance(x, (int, float)) and not isinstance(x, bool)
    text = arg.get("text") if kind == "type" and isinstance(arg, dict) else arg if kind == "type" else None
    if num(text):
        raise ValueError(f"type: {text!r} is a number in YAML; quote it (\"{text}\") so it is typed as written")
    if kind in ("click", "expect", "absent", "caption", "key") and num(arg):
        return {kind: str(arg)}, str(arg)
    if kind in ("click", "expect", "absent") and isinstance(arg, dict) and any(num(arg.get(k)) for k in ("label", "text")):
        arg = {**arg, **{k: str(arg[k]) for k in ("label", "text") if num(arg.get(k))}}
        return {kind: arg}, arg
    return step, arg


def settle_off(tape):
    """form-replay D1: whether the tape says `settle: off`; YAML reads a bare off/on as false/true, so both count."""
    v = tape.get("settle", "on")
    if v in ("off", False):
        return True
    if v in ("on", True):
        return False
    raise ValueError(f"tape: settle is on or off, not {v!r}")


def check_form_replay(tape, plan):
    """form-replay D4: `settle`, `click_wait` and anchored `at` are checked before any tool call."""
    def wait_ok(v, where):
        if v is None:
            return
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
            raise ValueError(f"{where}: click_wait is a number of seconds, 0 or more, not {v!r}")
    settle_off(tape)
    wait_ok(tape.get("click_wait"), "tape")
    for i, (s, _) in enumerate(plan):
        kind, arg = next(iter(s.items()))
        if not isinstance(arg, dict):
            continue
        where = f"step {i} ({kind})"
        wait_ok(arg.get("click_wait"), where)
        at = arg.get("at")
        if not isinstance(at, dict):
            continue
        if kind not in ("key", "type") or not arg.get("os") or not arg.get("into"):
            raise ValueError(f"{where}: an anchored at needs a key or type step with os: true and into:")
        if ("window" in at) == ("from" in at):
            raise ValueError(f"{where}: at names either window: or from:, not {sorted(at)}")
        if "window" in at and at["window"] not in ("centre", "left", "right"):
            raise ValueError(f"{where}: at.window is centre, left or right, not {at['window']!r}")
        for k in ("dx", "dy"):
            if k in at and (isinstance(at[k], bool) or not isinstance(at[k], (int, float))):
                raise ValueError(f"{where}: at.{k} is a number of pixels, not {at[k]!r}")
        extra = set(at) - {"window", "from", "dx", "dy"}
        if extra:
            raise ValueError(f"{where}: at has unknown fields {sorted(extra)}")


def resolve_all(steps, amap):
    return [resolve(s, amap) for s in steps]


def tape_answers(tape, amap, values, where="answers"):
    """prompt-answers: the tape's `answers:` list, resolved and checked like its steps. Each entry is
    {when: <selector or @map.name>, steps: [...], name?, once?}. `where` names the list in errors."""
    out = []
    for i, h in enumerate(tape.get("answers") or []):
        if not isinstance(h, dict) or "when" not in h or not isinstance(h.get("steps"), list) or not h["steps"]:
            raise ValueError(f"{where}[{i}]: write {{when: <selector>, steps: [...]}}")
        unknown = set(h) - {"when", "steps", "name", "once"}
        if unknown:
            raise ValueError(f"{where}[{i}]: unknown key(s) {sorted(unknown)}; an answer has when, steps, name, once")
        when = substitute(resolve({"expect": h["when"]}, amap)[0]["expect"], values)
        when = when if isinstance(when, dict) else {"label": when}
        if not any(when.get(k) for k in ("label", "id", "field", "role")):
            raise ValueError(f"{where}[{i}]: `when` names nothing (label, id, field or role)")
        plan = [(substitute(st, values), e) for st, e in resolve_all(h["steps"], amap)]
        check_selectors(plan)
        out.append({"name": h.get("name") or sel_name(when), "when": when, "plan": plan,
                    "once": h.get("once", True) is not False})
    return out


def with_map_answers(answers, amap, values, map_name=None):
    """map-answers: the map's `answers:` after the tape's, checked the same way; a tape answer with the same
    name replaces the map's (a pop-up every tape on the app may meet is written once, in the map)."""
    where = f"map {map_name!r} answers" if map_name else "map answers"
    try:
        mine = tape_answers({"answers": (amap or {}).get("answers")}, amap, values, where=where)
    except KeyError as e:                            # a misspelt @name inside a map answer
        raise ValueError(f"{where}: {e.args[0]}") from e
    names = {h["name"] for h in answers}
    for h in mine:
        if h["name"] in names:
            logger.info("map answer %r: the tape's own answer of that name is used", h["name"])
    return answers + [h for h in mine if h["name"] not in names]


# ---- tape variables (data-driven-import) -----------------------------------------------------------

VAR = re.compile(r"\$\{([A-Za-z_]\w*(?:\.local)?)\}")


def parse_vars(pairs):
    """--var name=value pairs; a value `@path` is a local file to upload (returned separately)."""
    values, uploads = {}, {}
    for pair in pairs or []:
        name, eq, value = pair.partition("=")
        if not eq or not re.fullmatch(r"[A-Za-z_]\w*", name):
            raise ValueError(f"--var {pair!r}: write name=value, or name=@local/file to upload it")
        if value.startswith("@"):
            path = os.path.abspath(os.path.expanduser(value[1:]))
            if not os.path.isfile(path):
                raise ValueError(f"--var {name}: no such file {path}")
            uploads[name] = path
        else:
            values[name] = value
    return values, uploads


def tape_values(declared, values, uploads):
    """The tape's `vars:` defaults, overridden by --var; uploads stand in as placeholders until the run."""
    out = {}
    for name, spec in (declared or {}).items():
        default = spec.get("default") if isinstance(spec, dict) else spec
        if default is not None:
            out[name] = str(default)
    out.update(values)
    for name, path in uploads.items():
        out[name], out[name + ".local"] = f"<{name} on the target>", path
    return out


def substitute(obj, values):
    """Replace ${name} in every string of a step; a name with no value stops before any tool call."""
    if isinstance(obj, str):
        missing = [n for n in VAR.findall(obj) if n not in values]
        if missing:
            raise ValueError(f"variable {missing[0]!r} has no value: pass --var {missing[0].split('.')[0]}=…")
        return VAR.sub(lambda m: values[m.group(1)], obj)
    if isinstance(obj, list):
        return [substitute(x, values) for x in obj]
    if isinstance(obj, dict):
        return {k: substitute(v, values) for k, v in obj.items()}
    return obj


ROW_VAR = re.compile(r"\$\{row\.([^}]+)\}")


def expand_each(steps, values):
    """`each: {file, steps}` repeated once per data row of the file, `${row.<column>}` replaced by that row's
    cell (row-loop). Expanded before the run, so the plan, the log and repair.md name the real steps; a missing
    column, an empty file or a nested `each` stops before any tool call. The file is read on the controller:
    `${name.local}` for an uploaded one."""
    out = []
    for i, st in enumerate(steps):
        if not (isinstance(st, dict) and "each" in st):
            if isinstance(st, dict) and ROW_VAR.search(json.dumps(st, ensure_ascii=False)):
                raise ValueError(f"step {i}: ${{row.…}} outside an `each`")
            out.append(st)
            continue
        arg = st["each"]
        if not isinstance(arg, dict) or not arg.get("file") or not isinstance(arg.get("steps"), list):
            raise ValueError(f"step {i}: each needs {{file, steps: [...]}}")
        if any(isinstance(x, dict) and "each" in x for x in arg["steps"]):
            raise ValueError(f"step {i}: an `each` inside an `each` is not supported")
        path = substitute(arg["file"], values)
        headers, rows = read_rows(path)
        if not rows:
            raise ValueError(f"step {i}: each: {path!r} has no data rows")
        used = set(ROW_VAR.findall(json.dumps(arg["steps"], ensure_ascii=False)))
        if used - set(headers):
            raise ValueError(f"step {i}: each: {path!r} has no column {sorted(used - set(headers))[0]!r} "
                             f"(its columns: {', '.join(headers)})")
        def fill(obj, row):
            if isinstance(obj, str):
                return ROW_VAR.sub(lambda m: str(row.get(m.group(1), "")).strip(), obj)
            if isinstance(obj, list):
                return [fill(x, row) for x in obj]
            if isinstance(obj, dict):
                return {k: fill(v, row) for k, v in obj.items()}
            return obj
        for row in rows:
            out += [fill(x, row) for x in arg["steps"]]
        logger.info("each: %d row(s) of %s, %d step(s) each", len(rows), path, len(arg["steps"]))
    return out


def upload_vars(host, uploads, values):
    """Copy each @file to %USERPROFILE%\\desktape\\in on the target; its variable becomes that path. On a local
    target the file is used where it is."""
    if not uploads:
        return values
    t = Target(host)
    if t.local:          # claude-plugin: the file is already here; its own path, not a copy under the profile
        for name, path in uploads.items():
            values[name] = os.path.abspath(path)
            logger.info("local target: ${%s} is %s, used in place", name, values[name])
        return values
    t.mkdir("desktape/in")
    profile = t.home()
    for name, path in uploads.items():
        base = os.path.basename(path)
        t.put(path, f"desktape/in/{base}")
        values[name] = profile + ("/desktape/in/" if t.posix else "\\desktape\\in\\") + base
        logger.info("uploaded %s to %s as ${%s}", path, values[name], name)
    return values


# ---- replay guards: a map's deny list, and dialogs a tape did not plan ----------------------------

class DeniedClick(PermissionError):
    """A click the map's deny list refuses (replay-guards D1)."""


def deny_entries(amap):
    """The map's `deny:` entries; raises ValueError on one that names no label, so a bad map stops early."""
    entries = (amap or {}).get("deny") or []
    for d in entries:
        if not (isinstance(d, dict) and (d.get("label") or d.get("match"))):
            raise ValueError(f"map deny: {d!r} needs a `label` or a `match`")
        if d.get("match"):
            re.compile(d["match"])
    return entries


def denied(entries, label, role=None, window=None):
    """The first deny entry matching an element, or None (replay-guards D1). `match` is a case-insensitive
    regular expression searched in the label; `window` is a prefix of the window's title."""
    label = label or ""
    for d in entries:
        if d.get("role") and d["role"] != role:
            continue
        if d.get("window") and not (window or "").startswith(d["window"]):
            continue
        if d.get("match") and re.search(d["match"], label, re.IGNORECASE):
            return d
        if d.get("label") and (label.startswith(d["label"]) if d.get("prefix") else label == d["label"]):
            return d
    return None


def check_tape_deny(plan, entries):
    """Refuse a tape whose click selector is itself denied, before any tool call (replay-guards D1).
    Entries tied to a window, and prefix selectors, are left to the check at click time."""
    plain = [d for d in entries if not d.get("window")]
    for i, (s, _) in enumerate(plan):
        if "click" in s:
            a = s["click"] if isinstance(s["click"], dict) else {"label": s["click"]}
            if a.get("label") is not None and not a.get("prefix") and (d := denied(plain, a["label"], a.get("role"))):
                raise DeniedClick(f"step {i}: click {a['label']!r} is denied by the map: {d}")


def expected_dialogs(tape, amap, plan):
    """A predicate on a dialog's title: does the tape plan it (replay-guards D3)?"""
    pats = [d if isinstance(d, dict) else {"title": d}
            for d in (tape.get("dialogs") or []) + ((amap or {}).get("dialogs") or [])]
    for s, _ in plan:
        kind, arg = next(iter(s.items()))
        if kind == "focus" and not (isinstance(arg, dict) and arg.get("title") is None):   # a bare window_id
            pats.append(arg if isinstance(arg, dict) else {"title": arg})
        elif kind in ("expect", "absent") and isinstance(arg, dict) and arg.get("role") == "Window":
            pats.append({"title": arg["label"], "prefix": arg.get("prefix", False)})
    return lambda t: any(t.startswith(p["title"]) if p.get("prefix") else t == p["title"] for p in pats)


def boxes(arg, where):
    """Redaction rectangles in recording pixels (video-redaction D2); raises ValueError on a malformed one,
    so a bad tape stops before any tool call."""
    if not isinstance(arg, list):
        raise ValueError(f"{where}: give a list of {{x, y, w, h}}, not {arg!r}")
    out = []
    for b in arg:
        if not (isinstance(b, dict) and all(isinstance(b.get(k), int) for k in "xywh")
                and b["x"] >= 0 and b["y"] >= 0 and b["w"] > 0 and b["h"] > 0):
            raise ValueError(f"{where}: {b!r} is not a rectangle {{x, y, w, h}} with a positive size")
        out.append({k: b[k] for k in "xywh"})
    return out


REDACT_MARGIN = 0.5   # seconds a step-scoped box is widened on both ends (video-redaction D2)
DIALOG_SETTLE = 1.0   # seconds before the after-the-last-step dialog check (replay-guards D4)


def redact_spans(tape_boxes, steps_boxes):
    """(start, end, box) for every box: tape-level ones for the whole video, step-scoped ones from
    (seconds, boxes) changes, each widened by the margin. End None: to the video's last frame, which comes
    after the runner's last clock reading (measured: the sidebar showed in the last 2 s otherwise)."""
    spans = [(0.0, None, b) for b in tape_boxes]
    for i, (t, bs) in enumerate(steps_boxes):
        end = steps_boxes[i + 1][0] + REDACT_MARGIN if i + 1 < len(steps_boxes) else None
        spans += [(max(0.0, t - REDACT_MARGIN), end, b) for b in bs]
    return spans


# ---- the cheap look (design D2) ---------------------------------------------------------------

# A tree line: `- [12] Button "Add" [id=… actions=[invoke]]`, or unindexed: `- Window "Title"`.
NODE = re.compile(r'^(\s*)- (?:\[\d+\] )?(\w+)(?: "(.*?)")?(?: \[(.*)\])?\]?\s*$')
ACTIONS = re.compile(r'actions=\[(.*?)\]')


def parse(line):
    """(indent, role, label, actions) of a tree line, or None."""
    m = NODE.match(line)
    if not m:
        return None
    a = ACTIONS.search(m.group(4) or "")
    return len(m.group(1)), m.group(2), m.group(3) or "", a.group(1) if a else ""


# macos-target D3: the driver's macOS tree in the Windows vocabulary, so the core needs no OS checks. Measured on
# Claude Desktop: `- [5] AXButton (Hide sidebar) [actions=[press,showmenu,scrolltovisible]]`,
# `- [4] AXStaticText = "Claude" [actions=[…]]`, `- [267] AXMenuItem "x" [id=itemSelected: actions=[cancel,press,pick]]`.
MAC_ROLES = {"StaticText": "Text", "Sheet": "Window",     # the same thing under its Windows name; a sheet is a dialog
             "TextField": "Edit", "TextArea": "Edit"}
MAC_NON_ACTIONS = {"showmenu", "scrolltovisible", "raise"}   # on every web element: not something to click
MAC_LINE = re.compile(r'^(\s*- )(\[\d+\] )?AX(\w+)(.*)$')
MAC_BRACKET = re.compile(r'\s\[([a-z_]+=.*)\]\s*$')
MAC_IGNORE = [{"subtree": {"role": "MenuBar"}}]       # the app menu bar: 161 items measured, recent file names among them


def mac_role(role):
    r = role[2:] if role and role.startswith("AX") else role
    return MAC_ROLES.get(r, r)


def mac_line(line):
    """One macOS tree line rewritten: role without `AX`, the description as the label when there is none, a
    text's value as its label, `= "v"` as `[value="v" …]`, and the non-actions dropped."""
    m = MAC_LINE.match(line)
    if not m:
        return line
    head, idx, role, rest = m.groups()
    role = mac_role("AX" + role)
    label = value = desc = None
    bracket = ""
    b = MAC_BRACKET.search(rest)
    if b:
        bracket, rest = b.group(1), rest[:b.start()]
    rest = rest.strip()
    while rest:
        if (q := re.match(r'"((?:[^"\\]|\\.)*)"\s*', rest)) and label is None:
            label = q.group(1)
        elif q := re.match(r'=\s*"((?:[^"\\]|\\.)*)"\s*', rest):
            value = q.group(1)
        elif rest.startswith("(") and rest.endswith(")"):
            desc, q = rest[1:-1], None
            break
        else:
            break                                 # something this rewrite does not know: keep the line's meaning
        rest = rest[q.end():]
    if not label:
        label = desc or (value if role == "Text" else None)
    a = ACTIONS.search(bracket)
    if a:
        acts = [x for x in a.group(1).split(",") if x and x not in MAC_NON_ACTIONS]
        bracket = (bracket[:a.start()] + (f"actions=[{','.join(acts)}]" if acts else "") + bracket[a.end():]).strip()
        bracket = re.sub(r":?\s*$", "", bracket) if not acts else bracket
    inner = " ".join(x for x in ((f'value="{value}"' if value is not None else ""), bracket) if x)
    return f'{head}{idx or ""}{role}' + (f' "{label}"' if label else "") + (f" [{inner}]" if inner else "")


def mac_values(text, elements):
    """A value only the structured elements carry (a checkbox's 0/1, measured on Claude's settings), written into
    its line, so `look` and `expect: {value: …}` see it."""
    vals = {e["element_index"]: e["value"] for e in elements if e.get("value") not in (None, "") and "element_index" in e}
    def add(m):
        line, idx = m.group(0), int(m.group(2))
        if idx not in vals or "value=" in line:
            return line
        v = str(vals[idx]).replace('"', '\\"')
        return re.sub(r'( \[(?=[a-z_]+=))|$', lambda b: f' [value="{v}" ' if b.group(1) else f' [value="{v}"]', line, count=1)
    return re.sub(r'^(\s*- \[(\d+)\] .*)$', add, text, flags=re.M)


def is_password(e):
    """driver-054 D5: the driver reports this element as a password field (UIA IsPassword, cua-driver 0.54.0+).
    Absent is not a yes. mac-password-subrole: the macOS driver reports a web password input only as the subrole
    AXSecureTextField (measured 2026-12-03, Chrome 158, Cua Driver 0.55.0)."""
    return e.get("is_password", e.get("isPassword")) is True or e.get("subrole") == "AXSecureTextField"


PASSWORD_MARK = re.compile(r"[\[ ]password(=yes)?[ \]]")


def mark_passwords(text, elements):
    """driver-054 D5: `password=yes` in the line of every element the driver reports as a password field, so `look`
    shows it."""
    idx = {e["element_index"] for e in elements if is_password(e) and "element_index" in e}
    if not idx:
        return text
    def add(m):
        line = m.group(0)
        if int(m.group(2)) not in idx or PASSWORD_MARK.search(line):     # 0.55.0 writes its own `password`
            return line
        return re.sub(r'( \[(?=[a-z_]+=))|$', lambda b: " [password=yes " if b.group(1) else " [password=yes]", line, count=1)
    return re.sub(r'^(\s*- \[(\d+)\] .*)$', add, text, flags=re.M)


def mac_tree(text):
    return "\n".join(mac_line(l) for l in text.splitlines())


# linux-target D3: the driver's AT-SPI tree in the Windows vocabulary. Measured 2026-12-05 (Cua Driver 0.55.0, GNOME on
# X11, Chrome and GNOME Terminal): `- [15] push button "Reload" (description "Reload this page") [actions=[press,
# showContextMenu]]`, `- [14] scroll bar "" value="0.0" [actions=[]] (unlabelled scroll bar; …)`, `- label = "x"`.
LINUX_ROLES = {"push button": "Button", "toggle button": "Button", "check box": "CheckBox",
               "radio button": "RadioButton", "entry": "Edit", "text": "Edit", "password text": "Edit",
               "spin button": "Spinner", "combo box": "ComboBox", "label": "Text", "static": "Text",
               "paragraph": "Text", "heading": "Text", "caption": "Text", "frame": "Window", "dialog": "Window",
               "alert": "Window", "file chooser": "Window", "window": "Window", "menu bar": "MenuBar",
               "menu": "MenuItem", "menu item": "MenuItem", "check menu item": "MenuItem",
               "radio menu item": "MenuItem", "page tab list": "Tab", "page tab": "TabItem", "list": "List",
               "list box": "List", "list item": "ListItem", "table": "Table", "tree table": "Tree", "tree": "Tree",
               "tree item": "TreeItem", "table row": "DataItem", "table cell": "DataItem", "link": "Hyperlink",
               "document web": "Document", "document frame": "Document", "document text": "Document",
               "terminal": "Document", "scroll bar": "ScrollBar", "scroll pane": "Pane", "tool bar": "ToolBar",
               "status bar": "StatusBar", "progress bar": "ProgressBar", "slider": "Slider", "image": "Image",
               "icon": "Image", "panel": "Group", "section": "Group", "filler": "Group", "form": "Group",
               "landmark": "Group", "separator": "Separator", "tool tip": "ToolTip", "notification": "Window"}
LINUX_NON_ACTIONS = {"showContextMenu", "clickAncestor"}
LINUX_CONTAINERS = {"Group", "Window", "Document", "Pane", "ToolBar"}   # `doDefault` alone is no target there
LINUX_LINE = re.compile(r'^(\s*- )(\[\d+\] )?([a-z][a-z ]*?)(?= "| =| \(| \[|$)(.*)$')


def linux_role(role):
    r = (role or "").strip()
    return LINUX_ROLES.get(r) or "".join(w[:1].upper() + w[1:] for w in r.split()) or r


def linux_actions(role, acts):
    acts = [x for x in acts if x and x not in LINUX_NON_ACTIONS]
    return [] if role in LINUX_CONTAINERS and set(acts) <= {"doDefault"} else acts


def linux_line(line):
    """One Linux tree line in the Windows shape `- [i] Role "label" [value="…" enabled=false actions=[…]]`: the role
    mapped, U+FFFC taken out of the label, the description as the label when there is none, `= "v"` and `value="v"`
    into the brackets, the driver's trailing hint dropped, context-menu actions not counted."""
    m = LINUX_LINE.match(line)
    if not m:
        return line
    head, idx, role, rest = m.groups()
    role = linux_role(role)
    label = value = desc = None
    bracket = ""
    rest = rest.strip()
    while rest:
        if (q := re.match(r'"((?:[^"\\]|\\.)*)"\s*', rest)) and label is None:
            label = q.group(1)
        elif q := re.match(r'=\s*"((?:[^"\\]|\\.)*)"\s*', rest):
            value = q.group(1)
        elif q := re.match(r'value="((?:[^"\\]|\\.)*)"\s*', rest):
            value = q.group(1)
        elif q := re.match(r'\(description "((?:[^"\\]|\\.)*)"\)\s*', rest):
            desc = q.group(1)
        elif q := re.match(r'\[([a-z_]+=(?:[^\[\]]|\[[^\]]*\])*)\]\s*', rest):
            bracket = q.group(1)
        elif q := re.match(r'\((?:[^()]|\([^()]*\))*\)\s*', rest):
            pass                                  # the driver's hint: "(closed menu, 5 items; …)"
        else:
            break
        rest = rest[q.end():]
    label = (label or "").replace("\ufffc", "").strip()
    if not label:
        label = (desc or "").replace("\ufffc", "").strip() or (value if role in ("Text", "Window") and value else "")
        if role == "Window" and label == value:
            value = None                          # `frame = "title"`: the title, not a value
    a = ACTIONS.search(bracket)
    if a:
        acts = linux_actions(role, a.group(1).split(","))
        bracket = (bracket[:a.start()] + (f"actions=[{','.join(acts)}]" if acts else "") + bracket[a.end():]).strip()
    inner = " ".join(x for x in ((f'value="{value}"' if value not in (None, "") else ""), bracket) if x)
    return f'{head}{idx or ""}{role}' + (f' "{label}"' if label else "") + (f" [{inner}]" if inner else "")


LINUX_OTHER_WINDOW = ("Cua Driver 0.55.0 on Linux read another window of the same program (measured with two Chrome "
                      "windows, whose tree titles end in the profile name); close the program's other windows")


def linux_other_window(tree_text, title):
    """linux-target: the top Window's label when it is plainly another window than `title`, else None."""
    top = next((n for n in map(parse, (tree_text or "").splitlines()) if n and n[1] == "Window"), None)
    if not top or not top[2] or not title:
        return None
    a, b = top[2].strip(), title.strip()
    return None if a.startswith(b) or b.startswith(a) else top[2]


def linux_tree(text):
    return "\n".join(linux_line(l) for l in text.splitlines())


def linux_element(e):
    """A structured element in the same vocabulary as its line (linux-target D3)."""
    e["role"] = linux_role(e.get("role") or "")
    e["label"] = (e.get("label") or "").replace("\ufffc", "").strip() or \
        (e.get("description") or "").replace("\ufffc", "").strip() or e.get("label", "")
    if e.get("label") == "" and e["role"] == "Text" and e.get("value"):
        e["label"] = e["value"]
    if isinstance(e.get("actions"), list):
        e["actions"] = linux_actions(e["role"], e["actions"])
    return e


def mac_element(e):
    """A structured element in the same vocabulary as its line (the label is already the description)."""
    e["role"] = mac_role(e.get("role") or "")
    if not e.get("label") and e["role"] == "Text" and e.get("value"):
        e["label"] = e["value"]
    return e


def ignores(amap, host):
    """The map's ignore regions, plus the menu bar on a macOS target (macos-target D3)."""
    own = list((amap or {}).get("ignore") or [])
    return own + MAC_IGNORE if host and Target(host).mac else own


# ---- selectors: label, automation id, caption (field-selectors) ------------------------------------------

TREE_ID = re.compile(r'^\s*- \[(\d+)\] .*?\bid=([^\s\]]+)')
EDITABLE = {"Edit", "Spinner", "ComboBox", "CheckBox", "RadioButton", "Document"}
SELECTOR_KEYS = ("label", "id", "field", "role")
SELECTOR_STEPS = ("click", "expect", "absent", "set")


def spaces(text):
    """Programs write „14 040 Ft" with a no-break space; a tape author types a plain one. Compare them as one."""
    return text.replace("\u00a0", " ").replace("\u202f", " ")


def sel_name(a):
    """How a step's selector is named in a message."""
    return a.get("label") or (a.get("id") and f"id={a['id']}") or (a.get("field") and f"field {a['field']}") \
        or a.get("role") or "?"


def nearest_labels(tree, label, role=None, n=3):
    """agent-efficiency D1: up to `n` `Role "Label"` lines of the tree whose labels are closest to `label`, best
    first: difflib's ratio on the caption text, more when one contains the other (nothing under NEAREST_FLOOR), then
    a little for the same role and for an element that has actions."""
    want = caption_text(label).lower()
    if not want:
        return []
    best = {}
    for node in map(parse, tree.splitlines()):
        if not node or not node[2].strip():
            continue
        _, r, lab, acts = node
        text = caption_text(lab).lower()
        if not text:
            continue
        like = difflib.SequenceMatcher(None, want, text).ratio() + (0.3 if want in text or text in want else 0)
        if like < NEAREST_FLOOR:
            continue                    # the role and actions only order; they never make a label "near"
        score = like + (0.1 if role and r == role else 0) + (0.05 if acts else 0)
        key = f'{r} "{lab}"'
        best[key] = max(best.get(key, 0), score)
    return [k for k, v in sorted(best.items(), key=lambda kv: -kv[1])][:n]


def caption_text(label):
    """A layout caption as a person reads it: the access-key `&` and a trailing colon dropped."""
    return re.sub(r"&(.)", r"\1", label or "").strip().rstrip(":").strip()


def select(elements, tree, label=None, role=None, prefix=False, id=None, field=None):
    """The elements matching every key given, in tree order. `id` is the automation id the tree prints as
    `[N] … id=X` (the driver labels a nameless control with it, but not a named one). `field` is the editable
    controls whose centre lies inside the smallest caption element reading that text (measured on a DevExpress
    layout: each caption's frame holds exactly its own input)."""
    hits = elements
    if label is not None and label.endswith("*") and len(label) > 1:
        label, prefix = label[:-1], True        # tolerant-replay: "Ügyfelek listája*" matches "(10)" and "(11)"
    if field is not None and field.endswith("*") and len(field) > 1:
        field, prefix = field[:-1], True
    if label is not None:
        hits = [e for e in hits if ((e.get("label") or e.get("name") or "").startswith(label) if prefix
                                    else (e.get("label") or e.get("name") or "") == label)]
    if role is not None:
        hits = [e for e in hits if e.get("role") == role]
    if id is not None:
        idx = {int(m.group(1)) for m in map(TREE_ID.match, (tree or "").splitlines()) if m and m.group(2) == id}
        hits = [e for e in hits if e.get("element_index") in idx]
    if field is not None:
        area = lambda e: (e.get("frame") or {}).get("w", 0) * (e.get("frame") or {}).get("h", 0)
        same = (lambda t: t.startswith(field)) if prefix and label is None else (lambda t: t == field)
        caps = sorted((e for e in elements if e.get("frame") and e.get("role") not in EDITABLE
                       and same(caption_text(e.get("label")))), key=area)   # prefix: a tab "List (21)"
        if not caps:
            return []
        f = caps[0]["frame"]
        inside = lambda e: (f["x"] <= e["frame"]["x"] + e["frame"]["w"] / 2 <= f["x"] + f["w"]
                            and f["y"] <= e["frame"]["y"] + e["frame"]["h"] / 2 <= f["y"] + f["h"])
        hits = [e for e in hits if e is not caps[0] and e.get("frame") and inside(e)    # a role given: any of it,
                and (role is not None or e.get("role") in EDITABLE                         # e.g. the field's own
                     or (e.get("role") == "Pane" and "set_value" in (e.get("actions") or [])))]   # drop-down button
    return hits


TOAST_CLOSE = {"close", "bezárás", "x", "×", "dismiss", "elvetés"}   # not OK: a warning with OK is a question


def is_toast(tree, title):
    """tolerant-replay D3: the Window node titled `title` holds no button but close-like ones."""
    lines, inside, depth = tree.splitlines(), False, None
    for l in lines:
        n = parse(l)
        if not n:
            continue
        if not inside:
            if n[1] == "Window" and n[2] == title:
                inside, depth = True, n[0]
            continue
        if n[0] <= depth:
            break
        if n[1] in ("Button", "SplitButton", "MenuItem", "RadioButton", "CheckBox", "Edit", "ComboBox") and \
                (n[2] or "").strip().lower() not in TOAST_CLOSE:
            return False
    return inside


SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")


def check_value_arg(i, arg):
    """value-prefix-check / mac-address-bar: `{role, prefix}`, or `{address_bar: true, prefix}` whose host ends in "/"."""
    if not (isinstance(arg, dict) and isinstance(arg.get("prefix"), str) and arg["prefix"]):
        raise ValueError(f"step {i}: check_value needs {{role, prefix}} or {{address_bar: true, prefix}}, both non-empty")
    if arg.get("address_bar") is not None:
        if arg["address_bar"] is not True or "role" in arg or "id" in arg:
            raise ValueError(f"step {i}: check_value: `address_bar: true` takes no role or id: it reads the browser's own bar")
        if not re.match(r"^[^/?#@\s]+/", SCHEME.sub("", arg["prefix"], count=1)):
            raise ValueError(f"step {i}: check_value: an address_bar prefix must name the host and the '/' after it, "
                             f"so another host that only starts the same way cannot pass")
    elif not (isinstance(arg.get("role"), str) and arg["role"]):
        raise ValueError(f"step {i}: check_value needs {{role, prefix}} or {{address_bar: true, prefix}}, both non-empty")


def address_bars(tree):
    """mac-address-bar D1: the element indexes of the Edits in a window's tree that are outside every page (WebArea,
    Document). Everything a page draws is inside its WebArea, an ARIA toolbar too (measured 2026-12-04: a page's fake
    `Toolbar` > `Edit "Address and search bar"` sat inside it); the browser's own bar is outside."""
    out, page = [], None
    for line in tree.splitlines():
        m = re.match(r"^(\s*)- (?:\[(\d+)\] )?(\w+)", line)
        if not m:
            continue
        depth = len(m.group(1))
        if page is not None and depth <= page:
            page = None
        if page is not None:
            continue
        if m.group(3) in ("WebArea", "Document"):
            page = depth
        elif m.group(3) == "Edit" and m.group(2):
            out.append(int(m.group(2)))
    return out


def address_matches(value, prefix):
    """mac-address-bar D2: Chrome's bar shows no scheme (https and http alike, measured): when either side has none,
    both are compared without it; when both have one, as written. win-hotkey-guard D3: the bar shows a site's root
    without its "/" (`example.com`, measured on Windows and macOS), so a bare host counts as the host and "/"."""
    def split(u):
        m = SCHEME.match(u)
        rest = u[m.end():] if m else u
        return (m.group(0).lower() if m else ""), rest + ("/" if re.fullmatch(r"[^/?#]+", rest) else "")
    (vs, v), (ps, p) = split(value), split(prefix)
    return (vs + v).startswith(ps + p) if vs and ps else v.startswith(p)


def shell_hotkey(step):
    """win-hotkey-guard D1: a hotkey with the Win key that is not one of the window-arranging arrows (Win+Down etc.
    keep the window in front)."""
    keys = [str(k).lower() for k in step.get("hotkey") or []] if isinstance(step, dict) else []
    return any(k in ("win", "lwin", "rwin", "windows") for k in keys) and \
        not all(k in ("win", "lwin", "rwin", "windows", "up", "down", "left", "right", "shift") for k in keys)


def check_selectors(plan):
    """Refuse a step whose selector names nothing to match (field-selectors), before any tool call."""
    for i, (s, _) in enumerate(plan):
        kind, arg = next(iter(s.items()))
        if kind in SELECTOR_STEPS and isinstance(arg, dict) and not any(arg.get(k) is not None for k in SELECTOR_KEYS) \
                and not (kind == "expect" and ("text" in arg or "file" in arg)):     # expect's own non-element forms
            raise ValueError(f"step {i}: {kind} needs a label, id, field or role to find its element")
        if kind == "set" and not isinstance(arg, dict):
            raise ValueError(f"step {i}: set needs {{label|id|field, value}}")
        if kind == "check_value":
            check_value_arg(i, arg)
        if kind in ("type", "key") and i and shell_hotkey(plan[i - 1][0]) and not (isinstance(arg, dict) and arg.get("into")):
            # win-hotkey-guard D1: a Win-key hotkey goes to the shell, whose window may open late or behind (measured:
            # Win+R, then the text went into the window in front and was sent there); the input must name its window
            raise ValueError(f"step {i}: {kind} right after a Win-key hotkey: say where it goes, `into: <window title>` "
                             f"(nothing is sent unless that window is in front), or put a `focus` step between them")
        if kind in SELECTOR_STEPS and isinstance(arg, dict) and arg.get("unique") and arg.get("nth", 1) != 1:
            raise ValueError(f"step {i}: {kind}: `unique: true` and `nth` contradict each other")
        if kind == "set":                    # secret-set: exactly one value source; env/file only as a secret
            given = [k for k in ("value", "env", "file") if k in arg]
            if len(given) != 1:
                raise ValueError(f"step {i}: set needs exactly one of value, env or file (got {', '.join(given) or 'none'})")
            if given[0] != "value" and not arg.get("secret"):
                raise ValueError(f"step {i}: set: a value from `env` or `file` must also say `secret: true`")


# ---- tables: a grid on screen, a file on disk (data-driven-import) --------------------------------------

VALUE = re.compile(r'\[value="((?:[^"\\]|\\.)*)"')


def read_tables(tree_text):
    """Every Table node of a tree: its Header labels, and one dict per ListItem row, header → cell. A cell
    comes from the row's DataItem whose label starts with the header ("Bruttó ár sor 2"), so column order
    and scrolling do not matter; a row without DataItems falls back to its value, cells separated by `;`
    in header order (how DevExpress grids report a row)."""
    tables, cur, depth, row = [], None, None, None
    for line in tree_text.splitlines():
        n = parse(line)
        if not n:
            continue
        if cur is not None and n[0] <= depth:
            cur = row = None
        if n[1] == "Table":
            cur, depth = {"label": n[2], "headers": [], "rows": [], "row_index": []}, n[0]
            tables.append(cur)
        elif cur is not None and n[1] == "Header":
            cur["headers"].append(n[2])
        elif cur is not None and n[1] == "ListItem":
            m = VALUE.search(line)
            row = {"_values": m.group(1).split(";") if m else [], "_depth": n[0]}
            cur["rows"].append(row)
            ix = re.search(r"\[(\d+)\]", line)
            cur["row_index"].append(int(ix.group(1)) if ix else None)
        elif row is not None and n[1] == "DataItem" and n[0] > row["_depth"]:
            head = max((h for h in cur["headers"] if n[2].startswith(h + " ") or n[2] == h), key=len, default=None)
            if head:
                m = VALUE.search(line)
                row[head] = m.group(1) if m else ""
    for t in tables:
        for r in t["rows"]:
            if not any(h in r for h in t["headers"]):
                r.update(zip(t["headers"], r["_values"]))
            del r["_values"], r["_depth"]
    return tables


def read_rows(path):
    """(headers, rows as dicts) of a .csv (`,` or `;`) or the first sheet of an .xlsx, standard library only."""
    if path.lower().endswith(".csv"):
        try:
            text = open(path, encoding="utf-8-sig").read()
        except UnicodeDecodeError:           # Excel's "CSV" on a Hungarian Windows is cp1250
            logger.warning("%s is not UTF-8; reading it as cp1250", path)
            text = open(path, encoding="cp1250").read()
        rows = list(csv.reader(text.splitlines(), delimiter=";" if text.split("\n", 1)[0].count(";") > text.split("\n", 1)[0].count(",") else ","))
    else:
        import zipfile, xml.etree.ElementTree as ET
        m = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
        z = zipfile.ZipFile(path)
        names = z.namelist()
        shared = [] if "xl/sharedStrings.xml" not in names else [
            "".join(t.text or "" for t in si.iter(m + "t")) for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall(m + "si")]
        sheet = sorted(n for n in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n))[0]
        rows = []
        for row in ET.fromstring(z.read(sheet)).iter(m + "row"):
            cells = {}
            for c in row.findall(m + "c"):
                col = 0
                for ch in re.match(r"[A-Z]+", c.get("r")).group(0):
                    col = col * 26 + ord(ch) - 64
                v = c.find(m + "v")
                if c.get("t") == "s":
                    cells[col - 1] = shared[int(v.text)]
                elif c.get("t") == "inlineStr":
                    cells[col - 1] = "".join(t.text or "" for t in c.iter(m + "t"))
                else:
                    cells[col - 1] = v.text if v is not None else ""
            rows.append([cells.get(i, "") for i in range(max(cells) + 1)] if cells else [])
    rows = [r for r in rows if any(str(x).strip() for x in r)]
    headers = [str(h).strip() for h in rows[0]]
    return headers, [dict(zip(headers, r)) for r in rows[1:]]


NUMBER = re.compile(r"(-?\d[\d\s\u00a0\u202f.,]*)\s*(?:Ft|HUF|EUR|€|\$|%|db|kg|g|l|m)?\.?")


def as_number(v):
    """135, "135 Ft", "1 190 Ft", "106,38 Ft", "1.190,50" → a float; None when the cell is not one number
    with at most a unit. A name or a code ("Alma 1kg", "A-1", "0012") stays text, so it is compared as text."""
    m = NUMBER.fullmatch(str(v).strip())
    if not m:
        return None
    t = re.sub(r"[\s\u00a0\u202f]", "", m.group(1))
    if re.match(r"-?0\d", t):                    # a leading zero: a code, not a number
        return None
    if "," in t and "." in t:                    # the later one is the decimal mark
        t = t.replace(".", "").replace(",", ".") if t.rfind(",") > t.rfind(".") else t.replace(",", "")
    elif "," in t:
        t = t.replace(",", ".") if t.count(",") == 1 else t.replace(",", "")
    elif t.count(".") > 1:
        t = t.replace(".", "")
    try:
        return float(t)
    except ValueError:
        return None


def compare_table(table, want, key, columns, file_key=None):
    """Mismatches between a grid and the file's rows, matched by the key column (data-driven-import)."""
    grid = {r[key].strip(): r for r in table["rows"] if r.get(key)}
    problems = []
    for row in want:
        k = str(row.get(file_key or key, "")).strip()
        g = grid.get(k)
        if g is None:
            problems.append(f"{k}: not in the grid")
            continue
        for gcol, fcol in columns.items():
            if gcol not in g:
                problems.append(f"{k} {gcol}: no such cell in the grid row (column not shown?)")
                continue
            gv = g[gcol]
            fv = row.get(fcol, "")
            a, b = as_number(gv), as_number(fv)
            same = abs(a - b) < 0.005 if a is not None and b is not None else str(gv).strip() == str(fv).strip()
            if not same:
                problems.append(f"{k} {gcol}: file {fv}, grid {gv}")
    return problems


def matches(node, sel):
    """A node against a selector `{label, role, prefix}`, the way a step resolves an element."""
    _, role, label, _ = node
    want = sel.get("label", "")
    return (role == sel["role"] if sel.get("role") else True) and \
        (label.startswith(want) if sel.get("prefix") else label == want)


def apply_ignore(lines, ignore):
    """Drop a map's ignore regions (design D4 of look-refinements): `subtree` hides an element and the
    lines indented under it; `from`/`until` hides a range up to, not including, the `until` line, and
    `from` alone hides to the end of the block it sits in (until the indentation falls below its own).
    Returns (kept lines, number of labelled lines hidden)."""
    if not ignore:
        return lines, 0
    kept, hidden, i = [], 0, 0
    while i < len(lines):
        n = parse(lines[i])
        rule = next((r for r in ignore if n and matches(n, r.get("subtree") or r.get("from") or {})), None)
        if not rule:
            kept.append(lines[i]); i += 1
            continue
        j = i + 1
        if "subtree" in rule:
            while j < len(lines) and (parse(lines[j]) or (n[0] + 1,))[0] > n[0]:
                j += 1
        elif "until" in rule:
            while j < len(lines) and not ((p := parse(lines[j])) and matches(p, rule["until"])):
                j += 1
        else:   # no `until`: to the end of the block the `from` line sits in
            while j < len(lines) and (parse(lines[j]) or (n[0],))[0] >= n[0]:
                j += 1
        hidden += sum(1 for l in lines[i:j] if (p := parse(l)) and p[2])
        i = j
    return kept, hidden


def compact(tree_text, texts=False):
    """One line per labelled element that has actions: `Role "label" (actions)` (≈330 tokens a busy
    screen, the full tree ≈2400), plus `Dialog "title"` for a window inside the top one, plus, with
    `texts`, `Text "…"` for each text node, cut to 120 characters."""
    lines = tree_text.splitlines() if isinstance(tree_text, str) else tree_text
    out = []
    for line in lines:
        n = parse(line)
        if not n or not n[2]:
            continue
        indent, role, label, actions = n
        if role == "Window":
            if indent > 0:
                out.append(f'Dialog "{label}"')
        elif actions and actions != "text":
            if "enabled=false" in line:      # driver-054: 0.47.20+ lists a disabled control with its actions
                out.append(f'{role} "{label}" (disabled)')
            else:
                out.append(f'{role} "{label}" ({actions}' + (", password" if PASSWORD_MARK.search(line) else "") + ")")
        # A Text whose only action is `text` is a description, not a target: only with `texts`.
        elif texts and role == "Text":
            out.append(f'Text "{label[:117] + "…" if len(label) > 120 else label}"')
    return out


MAC_OCR_SRC = os.path.join(HERE, "macos", "desktape-ocr.swift")
MAC_INPUT_SRC = os.path.join(HERE, "macos", "desktape-input.swift")


def mac_helper(t, src):
    """A Swift helper compiled on the target once per source version; returns its path under $HOME."""
    import hashlib
    name = os.path.splitext(os.path.basename(src))[0]
    exe = f"desktape/bin/{name}-" + hashlib.sha256(open(src, "rb").read()).hexdigest()[:12]
    t.mkdir("desktape/bin")
    if t.sh(f'test -x "$HOME/{exe}" && echo yes').stdout.strip() != "yes":
        t.put(src, f"desktape/{name}.swift")
        r = t.sh(f'swiftc -O -o "$HOME/{exe}" "$HOME/desktape/{name}.swift"')
        if r.returncode:
            raise RuntimeError(f"compiling {name} failed (Xcode or the Command Line Tools: xcode-select --install): "
                               f"{r.stderr.strip()[-300:]}")
        logger.info("compiled %s on %s: ~/%s", name, t.host, exe)
    return exe


def win_helper(t, src):
    """panel-live D5: a C# helper compiled on a Windows target once per source version, with the .NET Framework's own
    csc.exe; returns its path under %USERPROFILE%, cached per host for this run."""
    import hashlib
    if t.host in WIN_HELPERS:
        return WIN_HELPERS[t.host]
    name = os.path.splitext(os.path.basename(src))[0]
    exe = f"desktape\\bin\\{name}-" + hashlib.sha256(open(src, "rb").read()).hexdigest()[:12] + ".exe"
    t.mkdir("desktape/bin")
    if t.sh(f'if exist "%USERPROFILE%\\{exe}" echo yes').stdout.strip() != "yes":
        t.put(src, f"desktape/{name}.cs")
        r = t.sh(f'"{CSC}" /nologo /optimize /out:"%USERPROFILE%\\{exe}" "%USERPROFILE%\\desktape\\{name}.cs"')
        if r.returncode:
            raise RuntimeError(f"compiling {name} on {t.host} failed: {(r.stdout + r.stderr).strip()[-300:]}")
        logger.info("compiled %s on %s: %%USERPROFILE%%\\%s", name, t.host, exe)
    WIN_HELPERS[t.host] = exe
    return exe


def shlex_quote(s):
    import shlex
    return shlex.quote(s)


def mac_input(host, *args, audit=None, secret=False, stdin=None):
    """A person's pointer and keyboard on macOS (mac-file-dialog D1): events posted where a real keyboard's go, to
    the window in front, which is what reaches a file dialog. The caller has checked which window is in front."""
    import shlex
    t, t0 = Target(host), time.time()
    exe = mac_helper(t, MAC_INPUT_SRC)
    r = t.sh(f'"$HOME/{exe}" ' + " ".join(shlex.quote(str(a)) for a in args), input=stdin)
    if audit:
        shown = list(map(str, args)) + ([f"<stdin: {len(stdin)} characters>" if secret else f"<stdin: {stdin}>"] if stdin else [])
        audit.write(json.dumps({"ts": round(t0, 3), "tool": "mac_input", "args": {"argv": ["<redacted>"] if secret else shown},
                                "ok": r.returncode == 0, "ms": int((time.time() - t0) * 1000),
                                "summary": (r.stdout or r.stderr).strip()[:160]}, ensure_ascii=False) + "\n")
        audit.flush()
    if r.returncode:
        raise RuntimeError(f"mac input {args[0]}: {r.stderr.strip()[-300:] or r.returncode}")
    return r.stdout.strip()


OVERLAY_APPS = {"Cua Driver", "CuaDriver"}    # the agent cursor is an ordinary-layer window that never takes keys


def target_use(host):
    """real-click-policy D2: what a target is for; a profile with `tidy: minimize` is a person's machine."""
    return TARGET_USE.get(host) or ("personal" if TARGET_TIDY.get(host) == "minimize" else "test")


class NeedsPerson(AssertionError):
    """real-click-policy D3a: a real click would answer a system prompt; that stays a person's act (panel click)."""


def real_click_allowed(host, what, label=None, bookings=None, now=None):
    """real-click-policy D2: on a personal machine real input needs this session's own active booking. Checked before
    anything on the target moves (a window raised is already a change on a person's screen)."""
    now = now or time.time()
    if target_use(host) == "personal":
        mine = [b for b in (BoxLock(host).read_bookings() if bookings is None else bookings)
                if b.get("from", 0) <= now < b.get("until", 0) and b.get("label") == (label or BoxLock(host).label)]
        if not mine:
            raise AssertionError(f"{what}: {host} is a personal machine (use: personal) and this session has no "
                                 "active booking there; book it first. Nothing was clicked")


def mac_real_click(host, window, x, y, audit=None, label=None, bookings=None, now=None):
    """real-click-policy D1-D3a: one real click at screen point (x, y), in points, through desktape's input helper,
    only when the system's window list has `window` topmost there; on a personal target only inside the session's
    own booking. A point on a system prompt is refused: answering it is a person's act. Nothing is clicked otherwise."""
    real_click_allowed(host, f"real click at {x:.0f},{y:.0f}", label, bookings, now)
    at = mac_front_at(host, x, y, audit)
    top = at[0] if at else {}
    if is_prompt(top):
        raise NeedsPerson(f"real click at {x:.0f},{y:.0f}: the point is on a system prompt (owner {top.get('app')!r}, "
                          f"layer {top.get('layer')}); it needs a person (panel click) or a grant listed in the "
                          "target profile (`desktape.py grant`). Nothing was clicked")
    if top.get("window_id") == window.get("window_id") or (top.get("pid") == window.get("pid") and top.get("layer") == 0):
        mac_input(host, "click", round(x), round(y), audit=audit)
        return top
    raise AssertionError(f"real click at {x:.0f},{y:.0f}: the point is on {top.get('app') or 'no window'!r}, not on "
                         f"{window.get('title') or window.get('app_name')!r}. Nothing was clicked")


def mac_front_at(host, x, y, audit=None):
    """real-click-policy D1/D5: the windows containing screen point (x, y) in points, front to back, any layer, from
    the system's own window list, overlays and transparent windows left out."""
    out = []
    for line in mac_input(host, "front-at", round(x), round(y), audit=audit).splitlines():
        w = json.loads(line)
        if w.get("app") not in OVERLAY_APPS and float(w.get("alpha", 1)) > 0:
            out.append(w)
    return out


def is_prompt(w):
    """real-click-policy D3: a window a system process draws to ask the person (not on the ordinary layer, or owned by
    a system prompt agent)."""
    return bool(w) and (w.get("layer", 0) != 0 or w.get("app") in PROMPT_APPS)


def prompt_window(stack):
    """real-click-policy D3b: the prompt's own dialog in a `front-at` stack: the smallest prompt window in it. On macOS
    26 the topmost one is a full-screen "Notification Centre" layer (21) that stays after the prompt closes, and the
    dialog a `UserNotificationCenter` window under it; that layer's bounds would read the whole screen."""
    wins = [w for w in stack if is_prompt(w) and w.get("w", 0) > 0 and w.get("h", 0) > 0] or stack[:1] or [{}]
    return min(wins, key=lambda w: w.get("w", 0) * w.get("h", 0))


def prompt_box(stack):
    """The bounds (x0, y0, x1, y1) of `prompt_window(stack)`."""
    w = prompt_window(stack)
    return (w.get("x", 0), w.get("y", 0), w.get("x", 0) + w.get("w", 0), w.get("y", 0) + w.get("h", 0))


AGENT_OWN = ("claude", "cua driver", "cuadriver", "desktape", "terminal", "iterm", "sshd", "ssh-keygen", "python")


def agent_own_named(text):
    """real-click-policy D3b: whether a prompt's text names a program the agent itself runs through; granting one of
    those widens the agent's own reach, which stays a person's act (devauth's advice, 2026-11-27)."""
    t = norm_prompt(text)
    return any(re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", t) for w in AGENT_OWN)


def norm_prompt(text):
    """Prompt text compared loosely: case, curly quotes and runs of spaces do not matter."""
    t = (text or "").casefold().replace("\u201c", '"').replace("\u201d", '"').replace("\u2018", "'").replace("\u2019", "'")
    return re.sub(r"\s+", " ", t).strip()


def mac_screen_ocr(cua):
    """real-click-policy D3b: OCR of the whole screen on macOS, `(x, y, text)` per line in screen points (the line's
    centre). The driver takes the picture (a system prompt is in it; a window read would not show it), Apple Vision
    reads it on the target, and the picture is deleted there."""
    cua.call("get_desktop_state", {"max_image_dimension": 0, "session": f"desktape-grant-{os.getpid()}"}, timeout=20)
    img = next((c for c in cua.last.get("content", []) if c.get("type") == "image"), None)
    if not img:
        raise RuntimeError("OCR: the driver returned no screen image")
    data = base64.b64decode(img["data"])
    sc = cua.last.get("structuredContent") or {}
    png_w = int.from_bytes(data[16:20], "big") if data[:8] == b"\x89PNG\r\n\x1a\n" else 0
    native_w = int(sc.get("screenshot_original_width") or png_w or 1)
    factor = (native_w / (png_w or native_w)) / (float(sc.get("scale_factor") or 1.0) or 1.0)
    return [(l["x"] * factor, l["y"] * factor, l["text"]) for l in mac_ocr_png(Target(cua.host), data)]


def mac_ocr_png(t, data):
    """Apple Vision on the target over one PNG: [{text, x, y}] in the picture's pixels, the line's centre."""
    exe = mac_helper(t, MAC_OCR_SRC)                     # compiled once per source version
    with tempfile.TemporaryDirectory() as d:
        shot = os.path.join(d, "ocr-shot.png")
        open(shot, "wb").write(data)
        t.put(shot, "desktape/ocr-shot.png")
    try:
        r = t.sh(f'"$HOME/{exe}" "$HOME/desktape/ocr-shot.png"')
    finally:
        t.sh('rm -f "$HOME/desktape/ocr-shot.png"')        # no screenshot of the desktop is left behind
    if r.returncode:
        raise RuntimeError(f"OCR: {r.stderr.strip()[-300:] or 'the Vision helper failed'}")
    return json.loads(r.stdout or "[]")


def mac_grant(cua, button, dry_run=False, wait=4.0):
    """real-click-policy D3b: answer one system prompt on a Mac with a real click on `button`, only on a `use: test`
    target and only when a grant in its profile names that prompt's owner, a text it shows and that button. A personal
    machine's prompts stay a person's (D3a). The prompt's text is never logged or printed (it may name private things)."""
    host = cua.host
    if target_use(host) != "test":
        raise NeedsPerson(f"grant {button!r}: {host} is a personal machine (use: personal); its prompts stay a "
                          "person's (panel click). Nothing was clicked")
    grants = [g for g in TARGET_GRANTS.get(host, []) if norm_prompt(g["button"]) == norm_prompt(button)]
    if not grants:
        raise AssertionError(f"grant {button!r}: the target profile of {host} lists no grant with that button; the "
                             "owner's decision goes into its `grants:` first. Nothing was clicked")
    lines = mac_screen_ocr(cua)
    seen = []
    for x, y, text in lines:
        if norm_prompt(text) != norm_prompt(button):
            continue
        at = mac_front_at(host, x, y, cua.audit)
        top = at[0] if at else {}
        if not is_prompt(top):
            continue
        dialog = prompt_window(at)
        box = prompt_box(at)
        said = " ".join(t for ly, lx, t in sorted((round(ly), lx, t) for lx, ly, t in lines
                                                  if box[0] <= lx <= box[2] and box[1] <= ly <= box[3]))
        seen.append(top.get("app"))
        if agent_own_named(said):
            raise NeedsPerson(f"grant {button!r}: the prompt (owner {top.get('app')!r}) names one of the agent's own "
                              "programs; granting it widens the agent's own reach and stays a person's act. "
                              "Nothing was clicked")
        owner = norm_prompt(top.get("app")).replace("center", "centre")      # US or British English system names
        g = next((g for g in grants if norm_prompt(g["owner"]).replace("center", "centre") == owner
                  and norm_prompt(g["text"]) in norm_prompt(said)), None)
        if g is None:
            continue
        what = {"owner": top.get("app"), "button": g["button"], "decision": g["decision"], "x": round(x), "y": round(y)}
        if dry_run:
            logger.info("grant: dry run, would click %r on a %s prompt at %.0f,%.0f", button, top.get("app"), x, y)
            return {**what, "clicked": False}
        t0 = time.time()
        mac_input(host, "click", round(x), round(y), audit=cua.audit)
        gone, end = False, time.time() + wait
        while time.time() < end:
            time.sleep(0.4)
            if dialog.get("window_id") not in [w.get("window_id") for w in mac_front_at(host, x, y, cua.audit)]:
                gone = True                    # the dialog's own window, not the layer above it, which stays
                break
        if cua.audit:
            cua.audit.write(json.dumps({"ts": round(t0, 3), "tool": "grant", "ok": gone, "args": what,
                                        "ms": int((time.time() - t0) * 1000)}, ensure_ascii=False) + "\n")
            cua.audit.flush()
        logger.info("grant: clicked %r on a %s prompt at %.0f,%.0f (decision %s); prompt gone: %s",
                    button, top.get("app"), x, y, g["decision"], gone)
        if not gone:
            raise AssertionError(f"grant {button!r}: clicked, but the {top.get('app')!r} prompt is still there")
        return {**what, "clicked": True}
    raise AssertionError(f"grant {button!r}: " + (f"the prompts with that button on screen (owners {sorted(set(seen))}) "
                                                  "match no grant in the target profile" if seen else
                                                  "no system prompt with that button is on the screen")
                         + ". Nothing was clicked")


def mac_front(host, audit=None):
    """The window a keyboard's events go to (mac-file-dialog D1): the first ordinary window, front to back, that is
    not an overlay, from the system's own window list. None when there is none."""
    for line in mac_input(host, "front", audit=audit).splitlines():
        w = json.loads(line)
        if w.get("app") not in OVERLAY_APPS and float(w.get("alpha", 1)) > 0:
            return w
    return None


def pointer_glide(host, x, y, ms):
    """person-cursor D2: the real pointer to (x, y) screen points in `ms`, smoothly."""
    return mac_input(host, "glide", f"{float(x):.0f}", f"{float(y):.0f}", int(ms))


def mac_ocr(cua, win):
    """OCR of one window on macOS (macos-target D4): the driver takes the screenshot with its own Screen Recording
    grant, and Apple Vision reads the file on the target, which needs no permission. Lines are `x,y text` in
    screen points, top to bottom."""
    t = Target(cua.host)
    sc, _ = cua.call("get_window_state", {"pid": win["pid"], "window_id": win["window_id"],
                                          "include_accessibility_tree": False, "max_image_dimension": 0})
    img = next((c for c in cua.last.get("content", []) if c.get("type") == "image"), None)
    if not img:
        raise RuntimeError("OCR: the driver returned no screenshot of the window")
    found = mac_ocr_png(t, base64.b64decode(img["data"]))
    b, scale = sc.get("window_bounds") or {"x": 0, "y": 0}, float(sc.get("screenshot_scale") or 1.0)
    found.sort(key=lambda l: (l["y"], l["x"]))
    return [f'{int(b["x"] + l["x"] / scale)},{int(b["y"] + l["y"] / scale)} {l["text"]}' for l in found]


def ocr_lines(host, cua=None, win=None):
    """OCR (design D4). Windows: the whole screen, in the interactive session, through a one-off task deleted
    after the run. macOS: the window `win`, through the driver connection `cua` (macos-target D4)."""
    if cua is not None and cua.mac:
        return mac_ocr(cua, win)
    t, remote = Target(host), "desktape"
    # The parentheses matter: in cmd, `if … mkdir … & del …` puts the del inside the if, and a stale
    # ocr-done.txt from the previous run then returned the previous OCR result.
    t.sh(f'(if not exist "%USERPROFILE%\\{remote}" mkdir "%USERPROFILE%\\{remote}") & '
         f'del /q "%USERPROFILE%\\{remote}\\ocr-done.txt" "%USERPROFILE%\\{remote}\\ocr-out.json" 2>nul')
    t.put(os.path.join(HERE, "windows", "desktape-ocr.ps1"), f"{remote}/desktape-ocr.ps1")
    tr = HIDDEN + f"powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File \\\"%USERPROFILE%\\{remote}\\desktape-ocr.ps1\\\""
    t.sh(f'schtasks /create /tn desktape-ocr /tr "{tr}" /sc once /st 23:59 /it /f >nul && schtasks /run /tn desktape-ocr >nul',
         check=True)
    try:
        for _ in range(40):
            if "done" in t.sh(f'type "%USERPROFILE%\\{remote}\\ocr-done.txt" 2>nul').stdout:
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("OCR task did not finish in 20 s")
        raw = t.sh(f'type "%USERPROFILE%\\{remote}\\ocr-out.json"').stdout.lstrip("\ufeff")
    finally:
        # Nothing stays scheduled, and no screenshot of the desktop is left behind.
        t.sh(f'schtasks /delete /tn desktape-ocr /f >nul & del /q "%USERPROFILE%\\{remote}\\ocr-shot.png" '
             f'"%USERPROFILE%\\{remote}\\ocr-out.json" "%USERPROFILE%\\{remote}\\ocr-done.txt" 2>nul')
    d = json.loads(raw)
    if "error" in d:
        raise RuntimeError(f"OCR: {d['error']}")
    run = d["runs"][0] if isinstance(d["runs"], list) else d["runs"]
    return [f'{l["x"]},{l["y"]} {l["text"]}' for l in run["lines"]]


def describe_step(kind, arg):
    """A step as a person would name it, for the plain sentences (step-outcome-check D3)."""
    a = arg if isinstance(arg, dict) else {}
    if kind == "set":
        return f"setting {a.get('label')!r} to " + ("a secret" if a.get("secret") else repr(a.get("value")))
    if kind == "click":
        return f"clicking {a.get('label', arg)!r}"
    if kind == "type":
        return "typing a secret" if a.get("secret") else f"typing {str(a.get('text', arg))[:40]!r}"
    if kind == "key":
        return f"pressing {a.get('key', arg)}"
    if kind == "open_file":
        return f"opening {a.get('path')!r} in {a.get('dialog', 'Megnyitás')!r}"
    return f"{kind} {arg}"


def secret_text(a, kind="type"):
    """`type: {env: NAME, secret: true}` or `{file: PATH, secret: true}` (data-driven-import), and the same on `set`
    (secret-set): the text is read on the controller when the step runs, so it is never in the tape, the audit, a
    report or a caption."""
    if not a.get("secret"):
        raise ValueError(f"{kind}: text from `env` or `file` must also say `secret: true`")
    if "env" in a:
        if a["env"] not in os.environ:
            raise ValueError(f"{kind}: the environment variable {a['env']!r} is not set on the controller")
        return os.environ[a["env"]]
    path = os.path.expanduser(a["file"])
    if not os.path.isfile(path):
        raise ValueError(f"{kind}: no such file {path} on the controller")
    return open(path, encoding="utf-8").read().rstrip("\r\n")


SENDKEYS_NAMES = {"return": "{ENTER}", "enter": "{ENTER}", "tab": "{TAB}", "escape": "{ESC}", "esc": "{ESC}",
                  "up": "{UP}", "down": "{DOWN}", "left": "{LEFT}", "right": "{RIGHT}", "space": " ",
                  "delete": "{DEL}", "backspace": "{BS}", "home": "{HOME}", "end": "{END}"}


def sendkeys_text(text):
    """Literal text for WScript SendKeys: its special characters go in braces."""
    return "".join("{" + c + "}" if c in "+^%~(){}[]" else c for c in text)


def mac_path(t, path):
    """A macOS path with `~/`, `$HOME` and `${HOME}` expanded to the target user's home (macos-target D6)."""
    home = t.home()
    p = home + path[1:] if path == "~" or path.startswith("~/") else path
    return p.replace("${HOME}", home).replace("$HOME", home)


def remote_file_state(host, path):
    """(size, last write ticks) of a file on the target, or None (file-outcome-and-typing D1). Environment
    variables in the path are expanded there; on macOS `~/` and `$HOME` (macos-target D6)."""
    t = Target(host)
    if t.mac:
        import shlex
        q = shlex.quote(mac_path(t, path))
        out = t.sh(f"test -f {q} && stat -f '%z %m' {q}").stdout.strip().split()
        return (int(out[0]), int(out[1])) if len(out) == 2 and all(x.isdigit() for x in out) else None
    ps = ("$p=[Environment]::ExpandEnvironmentVariables('" + path.replace("'", "''") + "');"
          "$f=Get-Item -LiteralPath $p -ErrorAction SilentlyContinue;"
          "if($f -and -not $f.PSIsContainer){'' + $f.Length + ' ' + $f.LastWriteTimeUtc.Ticks}")
    enc = base64.b64encode(ps.encode("utf-16-le")).decode()
    out = Target(host).sh(f"powershell -NoProfile -EncodedCommand {enc}").stdout.strip().split()
    return (int(out[0]), int(out[1])) if len(out) == 2 and all(x.isdigit() for x in out) else None


def os_clipboard(host, text, audit=None):
    """The target's clipboard, in the desktop session (file-outcome-and-typing D3). On macOS `pbcopy` from SSH
    reaches the logged-in user's pasteboard (measured); the text goes on stdin, never on a command line, in
    UTF-8 whatever the SSH session's locale, and is read back (macos-target D6)."""
    t = Target(host)
    if t.mac:
        t0 = time.time()
        t.sh("LANG=en_US.UTF-8 pbcopy", input=text)
        back = t.sh("LANG=en_US.UTF-8 pbpaste").stdout
        out = {"clip": back == text}
        if audit:
            audit.write(json.dumps({"ts": round(t0, 3), "tool": "pbcopy", "args": {"clip": f"{len(text)} characters"},
                                    "ok": out["clip"], "ms": int((time.time() - t0) * 1000)}) + "\n")
            audit.flush()
        if not out["clip"]:
            raise AssertionError(f"paste: the clipboard did not take the text (it reads back {len(back)} characters)")
        return out
    out = os_input(host, "", "", audit, clip=text)
    if not out.get("clip"):
        raise AssertionError(f"paste: the clipboard did not take the text ({out.get('error') or 'no reason given'})")
    return out


def os_click(host, hwnd, x, y, audit=None):
    """One real mouse click at screen point x,y, only if it lands on window `hwnd` (two windows may share a
    title). For permission prompts that ignore UI Automation clicks (measured on Claude Desktop)."""
    out = os_input(host, "", "", audit, hwnd=hwnd, xy=[x, y])
    if not out.get("sent"):
        raise AssertionError(f"real click at {x},{y}: the point is not on window {hwnd} (front: {out.get('front')!r})")
    return out


def os_input(host, title, keys, audit=None, secret=False, at=None, file=None, hwnd=None, xy=None, clip=None, wait=None):
    """Send keys through Windows itself to the window titled `title` (data-driven-import), for dialogs whose
    UI Automation does not answer: a one-off task in the desktop session activates the window, checks that it
    is in front, and only then sends. Raises when the window could not be brought to the front.
    `wait`: seconds between a click and the keys (form-replay D3; the script's default is 0.3 s). With `hwnd` and
    `xy` and keys, the exact-point click is followed by the keys (form-replay D2)."""
    t, remote = Target(host), "desktape"
    t.sh(f'(if not exist "%USERPROFILE%\\{remote}" mkdir "%USERPROFILE%\\{remote}") & '
         f'del /q "%USERPROFILE%\\{remote}\\os-input-out.json" 2>nul')
    t.put(os.path.join(HERE, "windows", "os-input.ps1"), f"{remote}/os-input.ps1")
    tr = HIDDEN + f"powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File \\\"%USERPROFILE%\\{remote}\\os-input.ps1\\\""
    t0 = time.time()
    out = None
    try:
        with tempfile.TemporaryDirectory() as d:
            req = os.path.join(d, "os-input.json")
            json.dump({"title": title, "keys": keys, "at": at, "file": file, "hwnd": hwnd, "xy": xy, "clip": clip,
                       "wait_ms": None if wait is None else int(round(float(wait) * 1000))},
                      open(req, "w", encoding="utf-8"), ensure_ascii=False)
            t.put(req, f"{remote}/os-input.json")
        t.sh(f'schtasks /create /tn desktape-os-input /tr "{tr}" /sc once /st 23:59 /it /f >nul && schtasks /run /tn desktape-os-input >nul',
             check=True)
        for _ in range(40):
            raw = t.sh(f'type "%USERPROFILE%\\{remote}\\os-input-out.json" 2>nul').stdout.lstrip("\ufeff").strip()
            if raw:
                out = json.loads(raw)
                break
            time.sleep(0.5)
    finally:
        # Nothing stays scheduled, and the typed text does not stay on the target.
        t.sh(f'schtasks /delete /tn desktape-os-input /f >nul & del /q "%USERPROFILE%\\{remote}\\os-input.json" '
             f'"%USERPROFILE%\\{remote}\\os-input-out.json" 2>nul')
    if audit:
        audit.write(json.dumps({"ts": round(t0, 3), "tool": "os_input", "args": {"title": title, "keys": "<redacted>" if secret else keys,
                                "file": file, "clip": None if clip is None else f"{len(clip)} characters"},
                                "ok": bool(out and (out.get("closed") if file else out.get("clip") if clip is not None else out.get("sent"))), "ms": int((time.time() - t0) * 1000),
                                "summary": json.dumps(out, ensure_ascii=False)[:160]}, ensure_ascii=False) + "\n")
        audit.flush()
    if out is None:
        raise RuntimeError("os input: the task did not finish in 20 s")
    if hwnd and keys:                    # form-replay D2: a click at an exact point, then the keys
        if not out.get("sent"):
            raise AssertionError(f"os input into {title!r}: the point {out.get('at')} is not on that window "
                                 f"(the window in front is {out.get('front')!r}); nothing was sent")
        logger.info("os input into %r: clicked %s, then sent the keys", title, out.get("at"))
        return out
    if hwnd or clip is not None:
        return out
    if file:
        if not out.get("found"):
            raise AssertionError(f"open_file: no file dialog titled {title!r} is open")
        if not out.get("set"):
            raise AssertionError(f"open_file: the file name box of {title!r} did not take the path"
                                 + (f" (it reads back {out['readback']!r})" if out.get("readback") is not None else
                                    f" (no file name box found; its controls: {out.get('controls', '?')[:300]})"))
        if out.get("closed"):
            logger.info("open_file: %r opened %s", title, file)
        return out                           # a box that came up instead: the runner reads and quotes it
    if not out.get("sent"):
        raise AssertionError(f"os input into {title!r}: the window in front is {out.get('front')!r}; nothing was sent")
    logger.info("os input into %r: sent", title)


# ---- the runner ---------------------------------------------------------------------------------

BUSY_WAIT = 30.0            # busy-window: extra seconds for a program whose tree walk returns nothing yet
SETTLE_MAX = 5.0            # tolerant-replay D2: the longest settle-wait after an action
FOCUS_WAIT = 8.0        # focus: how long a window may take to appear or take its title
KEEP_FOR = 2.0          # agent-efficiency D3: how long a window list or tree read before an action is used again
NEAREST_FLOOR = 0.45    # agent-efficiency D1: below this similarity a label is not suggested
EFFECT_WAIT = 3.0       # step-effect-check D2: how long a click or typed text has to show an effect
CLOSE_LABELS = {"OK", "Cancel", "Close", "Save", "Yes", "No", "Igen", "Nem", "Mégse", "Bezárás", "Mentés"}
INDEX = re.compile(r"\[\d+\] ")      # element indices change between snapshots; they are not an effect


def shape(tree_text):
    """The tree's own lines without element indices (D2). The driver appends notes such as "Invalidated
    snapshots …: their element_tokens are stale" that change on every snapshot (measured), so they are left out."""
    return "\n".join(INDEX.sub("", l) for l in tree_text.splitlines() if l.lstrip().startswith("- "))


# covered-window-guard: windows that are always on top and cover nothing a person would close
SHELL_WINDOWS = {("cua-driver.exe", None), ("TextInputHost.exe", None), ("explorer.exe", "Program Manager"),
                 ("explorer.exe", "PopupHost"),
                 # the shell's own host (Start, notifications): on some Windows 11 builds its window is always
                 # listed over the desktop without being drawn (measured, a Hungarian build 26300 VM)
                 ("ShellExperienceHost.exe", None),
                 ("Cua Driver", ""), ("loginwindow", "")}      # macOS: the driver's cursor overlay; the login shield


def overlap(a, b):
    return (a and b and min(a["x"] + a["width"], b["x"] + b["width"]) > max(a["x"], b["x"])
            and min(a["y"] + a["height"], b["y"] + b["height"]) > max(a["y"], b["y"]))


# scene-tidy D2: programs a `tidy` step never closes; macOS's permission prompts are reported as left open
SYSTEM_APPS = {"Finder", "Dock", "SystemUIServer", "Control Center", "Notification Center", "loginwindow",
               "WindowManager", "Window Server", "Cua Driver", "Universal Control", "Spotlight", "TextInputMenuAgent",
               "cua-driver.exe", "TextInputHost.exe", "ShellExperienceHost.exe",   # Explorer: its folder windows close
               "StartMenuExperienceHost.exe", "SearchHost.exe"}
PROMPT_APPS = {"universalAccessAuthWarn", "UserNotificationCenter", "CoreServicesUIAgent", "SecurityAgent"}
# scene-tidy D4: remote-access programs carry a person's own session to the machine; never closed
REMOTE_APPS = {"rustdesk", "teamviewer", "anydesk", "screen sharing", "mstsc", "parsec", "splashtop"}
TIDY_WAIT = 8.0
# A macOS permission prompt's title -> the driver's permission name and the System Settings pane (scene-tidy D7)
MAC_PROMPTS = {"Screen Recording": ("Screen Recording", "Screen & System Audio Recording"),
               "Accessibility Access": ("Accessibility", "Accessibility")}


def mac_permissions_granted(host):
    """The driver's own permissions, as its daemon reports them: {"Accessibility": True, "Screen Recording": True}."""
    r = Target(host).sh(f"{MAC_DRIVER} permissions status")
    return {m.group(1).strip(): "granted" in m.group(2) for m in re.finditer(r"^([A-Za-z ]+):\s+(.+)$", r.stdout, re.M)}


def permission_howto(app, pane):
    return f"System Settings → Privacy & Security → {pane} → turn on {app}"


def driver_pids(host):
    """The driver's processes and every ancestor (scene-tidy D4): a window in that tree hosts the driver, and
    closing it stops the driver (measured on Windows: a terminal that hosted `cua-driver serve`). Raises when
    the tree cannot be read, so `tidy` closes nothing rather than guess."""
    t = Target(host)
    if t.mac:
        out = t.sh("for p in $(pgrep -f 'cua-driver'); do while [ \"${p:-1}\" -gt 1 ]; do echo $p; "
                   "p=$(ps -o ppid= -p $p | tr -d ' '); done; done").stdout
    else:
        ps = ("$a=Get-CimInstance Win32_Process|Select ProcessId,ParentProcessId,Name;$s=@{};"
              "foreach($p in ($a|?{$_.Name -like 'cua-driver*'})){$c=$p;while($c -and -not $s[$c.ProcessId]){"
              "$s[$c.ProcessId]=1;$c=$a|?{$_.ProcessId -eq $c.ParentProcessId}|Select -First 1}};'ok '+($s.Keys -join ' ')")
        out = t.sh(f"powershell -NoProfile -EncodedCommand {base64.b64encode(ps.encode('utf-16-le')).decode()}").stdout
        if not out.strip().startswith("ok"):
            raise RuntimeError(f"tidy: could not read the target's process tree ({out.strip()[:200] or 'no answer'}); "
                               "nothing was closed")
        out = out.strip()[2:]
    return {int(x) for x in out.split() if x.isdigit()}


def app_is(w, name, prefix=False):
    """The window's program by name, case and `.exe` ignored."""
    app = (w.get("app_name") or "").lower().removesuffix(".exe")
    want = str(name).lower().removesuffix(".exe")
    return app.startswith(want) if prefix else app == want


def tidy_match(w, entry, cmdline):
    """A `keep` / `minimize` entry against a window (scene-tidy D5): a string is a program name or the start of a
    window title; a dict ANDs `app`, `title` (start), `pid`, `cmdline_has` and `cmdline_lacks`. Matching by
    process is what tells two windows titled "Claude" of two programs apart."""
    if not isinstance(entry, dict):
        return app_is(w, entry) or (w.get("title") or "").startswith(str(entry))
    if "pid" in entry and w.get("pid") != int(entry["pid"]):
        return False
    if "app" in entry and not app_is(w, entry["app"]):
        return False
    if "title" in entry and not (w.get("title") or "").startswith(str(entry["title"])):
        return False
    if "cmdline_has" in entry or "cmdline_lacks" in entry:
        line = cmdline(w.get("pid"))
        if line is None:
            raise ValueError(f"tidy: this target's command lines cannot be read, so {entry} cannot be matched; "
                             "match by `pid` instead")
        if "cmdline_has" in entry and str(entry["cmdline_has"]) not in line:
            return False
        if "cmdline_lacks" in entry and str(entry["cmdline_lacks"]) in line:
            return False
    return True


def process_cmdline(host, pid):
    """A process's command line on the target, or None where it cannot be read (Windows over SSH: CIM is denied
    to a standard user, measured 2026-10-25)."""
    t = Target(host)
    if not t.posix:
        return None
    return t.sh(f"ps -o command= -p {int(pid)}").stdout.strip()


def own_pids():
    """This process and its ancestors: a local `tidy` must not quit the terminal or app desktape runs in."""
    pids, pid = set(), os.getpid()
    while pid and pid not in pids and os.name != "nt":
        pids.add(pid)
        try:
            pid = int(subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True).stdout.strip() or 0)
        except (OSError, ValueError) as e:
            logger.warning("tidy: could not walk the process tree at pid %s: %s", pid, e)
            break
    return pids


def screen_locked(host):
    """macOS: is the console session behind the lock screen? (macos-target D9; the session's own flag)"""
    try:
        return '"CGSSessionScreenIsLocked"=Yes' in Target(host).sh("ioreg -n Root -d1").stdout
    except (OSError, subprocess.SubprocessError) as e:
        logger.warning("could not ask %s whether its screen is locked: %s", host, e)
        return False


def front_ok(r, window_id):
    """macOS: did bring_to_front leave this window in front? (the driver verifies it itself; measured)"""
    seen = (r.get("observed") or {}).get("frontmost_ordinary_window_id")
    return seen == window_id if seen is not None else bool((r.get("exact_window_effect") or {}).get("verified"))


# ---- step-outcome-check: what a step is for, and the program's own failures --------------------------

OUTCOME_WAIT = 10.0      # seconds a step waits for its `expect:` outcome (D1)
READ_DEADLINE = 4.0      # reading a window that appeared: a dialog's UI Automation may not answer
FAILURE_WORDS = ["hiba", "hibát", "hibaüzenet", "nem található", "nem találja", "nem sikerült", "sikertelen",
                 "érvénytelen", "nincs telepítve", "nem lehet", "nem létezik", "nem érhető el", "error", "invalid",
                 "failed", "not found", "does not exist", "cannot", "could not", "unable to"]


def failure_word(text, words, ignore=()):
    """The first failure word in `text` as a whole word (D2), after removing the map's `failure_ignore` phrases;
    None when there is none. "hibás" is not "hiba": a count like "0 db hibás" is not a failure."""
    low = (text or "").lower()
    for phrase in ignore:
        low = low.replace(phrase.lower(), " ")
    for w in words:
        if re.search(r"(?<!\w)" + re.escape(w.lower()) + r"(?!\w)", low):
            return w
    return None


def tree_words(tree_text):
    """The readable words of a tree: labels and values, one per line, for quoting a window."""
    out = []
    for line in tree_text.splitlines():
        n = parse(line)
        if not n:
            continue
        m = VALUE.search(line)
        for t in (n[2], m.group(1) if m else ""):
            if t and t not in out:
                out.append(t)
    return out


ITEM_ROLES = {"ListItem", "DataItem", "TreeItem", "Row", "DataGridRow", "MenuItem", "TabItem"}


class OutcomeFailed(AssertionError):
    """A step whose purpose was not reached, said in plain words (step-outcome-check D3)."""


class ProgramFailure(OutcomeFailed):
    """The program itself said that something failed (D2); quoted in the alert at once."""


class NoEffect(AssertionError):
    """A step the driver accepted that changed nothing it should have (step-effect-check D2, D3)."""


class NotPassword(AssertionError):
    """driver-054 D5: a selector with `password: true` matched an element the driver does not report as one."""


class WrongValue(AssertionError):
    """value-prefix-check D1: the window's top element of a role is missing, not one, or its value does not start
    with the text the step names; the steps after it are not run."""


WRONG_VALUE_END = "so the steps after it were not run"     # value-prefix-check D3: a caller pins this sentence


class AmbiguousElement(AssertionError):
    """unique-selector: a selector with `unique: true` matched more than one element."""


class TypedOther(AssertionError):
    """type-verify-whole: a field reads a text like the typed one, but not it (a keystroke lost or doubled)."""
    def __init__(self, read):
        super().__init__(read)
        self.read = read


BROWSER_APPS = {"chrome", "msedge", "google chrome", "microsoft edge"}
BROWSER_TITLES = (" - Google Chrome", " - Microsoft Edge", " - Microsoft\u200b Edge")
BROWSER_REREAD = 1.5    # chrome-page-text: seconds before a browser window with no page is read again
# measured 2026-11-14: with the display off (power settings, nobody at the PC) Chrome treats every window as
# hidden, draws no page and builds no page tree, with or without --force-renderer-accessibility
BROWSER_HIDDEN_HINT = ("Chrome builds no page for a window it counts as hidden, as when the display is off; wake "
                       "the display, or start the browser with --disable-features=CalculateNativeWinOcclusion "
                       "(knowledge/windows.md)")


def browser_window(app, title):
    """A Chromium browser's window: by its program, or by the title's suffix when the driver gives no program."""
    a = (app or "").lower().removesuffix(".exe")
    return a in BROWSER_APPS or any((title or "").endswith(t) for t in BROWSER_TITLES)


def has_page(tree):
    """The tree has a web page in it (a `Document` line)."""
    return any(n and n[1] == "Document" for n in map(parse, (tree or "").splitlines()))


def read_page_again(r):
    """chrome-page-text: Chrome builds a page's UI Automation tree only after a client asked for it, so the first
    read of a browser window lists only the browser's own controls (measured 2026-11-14, Chrome 157). Read such a
    window once more; True when it was read again."""
    if not browser_window(getattr(r, "app", ""), r.title) or has_page(r.tree):
        return False
    time.sleep(BROWSER_REREAD)
    r.snapshot()
    logger.info("%r: no page in the first read of a browser window; read again (page %s)", r.title,
                "found" if has_page(r.tree) else "still missing")
    return True


TYPE_CHUNK = 16         # type-verify-whole: characters in one driver call when a text is retyped in chunks
TYPE_CHUNK_PAUSE = 0.15


TEXT_ROLES = ("Edit", "ComboBox", "Text", "Document")   # whose label may be what a field shows


def field_values(tree):
    """The `[value="…"]` texts of a tree, unescaped, and the labels of its text-like lines: Claude Desktop's URL
    ComboBox has no value and shows its text in the label (`ComboBox "URL https://…"`, measured 2026-11-14)."""
    vals = [re.sub(r'\\(.)', r'\1', m.group(1)) for m in VALUE.finditer(tree)]
    return vals + [n[2] for n in map(parse, tree.splitlines()) if n and n[1] in TEXT_ROLES and n[2]]


def typed_shows(text, tree):
    """The whole typed text is in the window: in a field's value or anywhere in the tree as written."""
    t = spaces(text)
    return t in spaces(tree) or any(t in spaces(v) for v in field_values(tree))


def typed_like(text, tree):
    """A field value that is the typed text with a keystroke or a few wrong (type-verify-whole): it starts or ends
    like the text, and is close to it; None when no field reads like it (the field cannot be read)."""
    t, head, tail = spaces(text), spaces(text)[:8], spaces(text)[-8:]
    best, score = None, 0.0
    for v in map(spaces, field_values(tree)):
        if not v or not (head in v or v.endswith(tail)):
            continue
        r = difflib.SequenceMatcher(None, t, v[-len(t) - 4:]).ratio()
        if r > score:
            best, score = v, r
    return best if score >= 0.75 else None


class Runner:
    def __init__(self, cua, mode):
        self.cua, self.mode = cua, mode
        self.win = None          # {"pid":…, "window_id":…}
        self.same_title = []     # focus-window-id: the other windows of the focused title
        self.elements = []       # last snapshot's structured elements
        self.tree = ""           # last snapshot's text, for the compact list
        self.snapshots = 0
        self.captions = []       # (seconds since recording start, text)
        self.redactions = []     # (seconds since recording start, boxes from then on)
        self.t_rec = None
        self.title = None        # the focused window's title, for deny entries tied to a window
        self.app = ""            # the focused window's program (chrome-page-text: a browser is read twice)
        self.deny = []           # the map's deny entries (replay-guards D1)
        self.expected = None     # a title predicate; None: no dialog check (replay-guards D3)
        self.answers = []        # prompt-answers: [{"name", "when", "steps", "once", "fired", "seen"}]
        self.answering = False   # an answer's own steps answer nothing (no nesting)
        self.answered = []       # [{"name", "at"}] for the summary
        self.secondary = False   # the focused window is not its process's biggest one (step-effect-check D2)
        self.checks = []         # check_table results, for the summary (data-driven-import)
        self.planned = None      # dialog titles a step may open without naming them (step-outcome-check D4)
        self.blocked_by = None   # what held the window when focus could not bring it to the front
        self.failure_words, self.failure_ignore = list(FAILURE_WORDS), []
        self.failure_lines = True  # map `failure_lines: false`: a chat's text is content, only new windows count
        self.baseline = set()    # the process's window ids when the window was focused
        self.dirty = False       # an action happened since the last snapshot
        self.quiet = False       # form-replay D1: the tape's `settle: off`, no window reads around acting steps
        self.click_wait = None   # form-replay D3: the tape's `click_wait:` (None: os-input.ps1's own 0.3 s)
        self.typing, self.typing_cps = "fast", 12.0   # file-outcome-and-typing: the tape's typing mode
        self.cursor, self.glide_ms = "agent", 500       # person-cursor: the tape's cursor
        self.front = None        # macOS: the driver's answer to the last bring_to_front (macos-target D8)
        self.tidied = None       # scene-tidy: what the last `tidy` closed and left open

    def snapshot(self):
        sc, text = self.cua.call("get_window_state", dict(self.win))
        self.elements, self.tree = sc.get("elements", []), text
        self.shot = (sc.get("screenshot_width"), sc.get("screenshot_height"))     # click-offscreen D1
        # the driver's walk ran out of time before the first node: the program is busy (measured: a list tab of an
        # accounting program loading, >8 s), not empty, so nothing may count as missing or gone (busy-window)
        self.busy = not self.elements and "PARTIAL TREE" in (text or "")
        self.snapshots += 1
        self.dirty = False
        self.read_mark = (getattr(self.cua, "acts", None), time.time())    # agent-efficiency D3
        return self.elements

    def kept(self, mark):
        """agent-efficiency D3: a read is still the screen as it is when no call that may act went to the driver
        since, it is under KEEP_FOR old, and the driver counts its calls (a test's fake does not: never kept)."""
        if not mark or mark[0] is None or mark[0] != getattr(self.cua, "acts", None):
            return False
        return time.time() - mark[1] <= KEEP_FOR

    def window_list(self, keep=False):
        """The windows now. With `keep`, the list read since the last action when it is kept (agent-efficiency
        D3): only the reads before an action ask for it; a poll after one always reads again."""
        k = getattr(self, "kept_windows", None)
        if keep and k and self.kept(k[1]):
            return k[0]
        wins = self.cua.call("list_windows", {})[0].get("windows", [])
        self.kept_windows = (wins, (getattr(self.cua, "acts", None), time.time()))
        return wins

    def drop_kept(self):
        """Something may have acted outside the driver's calls (an OS-level key, a file opened over SSH)."""
        self.kept_windows, self.read_mark = None, None

    def check_dialogs(self, retried=False):
        """Stop on a dialog the tape did not plan (replay-guards D2): a Window inside the tape's window, or a
        new titled top-level window of the same process."""
        if self.expected is None or self.win is None or getattr(self, "answering", False):
            return                   # map-answers: an answer's steps act on the very prompt it answers
        if self.dirty and not self.quiet:
            self.snapshot()
        # form-replay D1: with `settle: off` only the window list is checked, the tape's window is not read
        found = [] if self.quiet else [(n[2], "dialog") for n in map(parse, self.tree.splitlines())
                                       if n and n[1] == "Window" and n[0] > 0 and n[2]]
        wins = self.window_list(keep=True)
        found += [(w.get("title"), "window") for w in wins
                  if w.get("pid") == self.win["pid"] and w.get("window_id") != self.win["window_id"]
                  and w.get("window_id") not in self.baseline and w.get("title")]
        toasts = [t for t, kind in found if kind == "dialog" and not self.expected(t) and is_toast(self.tree, t)]
        for t in toasts:                         # tolerant-replay D3: a window without choices is information
            if t not in getattr(self, "toasts_seen", set()):
                logger.info("toast in %r: %s (no choices; not a failure)", self.title, t)
                self.toasts_seen = getattr(self, "toasts_seen", set()) | {t}
        bad = [f'{kind} "{title}"' for title, kind in found if not self.expected(title) and title not in toasts]
        self.check_covered(wins)
        if bad and not retried and self.answer_prompts():
            logger.info("unexpected %s in %r answered; checking again", ", ".join(bad), self.title)
            return self.check_dialogs(retried=True)   # map-answers: a dialog an answer closed is no failure
        if bad:
            logger.warning("unexpected %s in %r (pid %s)", ", ".join(bad), self.title, self.win["pid"])
            raise AssertionError(f"unexpected {', '.join(bad)}: name it in the tape's `dialogs:` if it is planned")

    @property
    def mac(self):
        return getattr(self.cua, "mac", False)

    def mac_cover(self, windows):
        """macOS (macos-target D8): `z_index` is not the stacking order there (measured), so the verdict is the
        driver's own answer to the last bring_to_front: the window in front, or what is in front instead."""
        if not self.front or front_ok(self.front, self.win["window_id"]):
            return []
        fid = (self.front.get("observed") or {}).get("frontmost_ordinary_window_id")
        w = next((w for w in windows if w.get("window_id") == fid), None)
        return [f'"{w.get("title")}" ({w.get("app_name")})' if w else f"window {fid}"]

    def covering(self, windows):
        """Other programs' windows on screen above the focused one and overlapping it (covered-window-guard)."""
        if self.mac:
            return self.mac_cover(windows)
        me = next((w for w in windows if w.get("window_id") == self.win["window_id"]), None)
        if not me or me.get("z_index") is None:
            return []
        return [f'"{w.get("title")}" ({w.get("app_name")})' for w in windows
                if w.get("pid") != self.win["pid"] and w.get("is_on_screen") and not w.get("minimized")
                and (w.get("z_index") or -1) > me["z_index"] and overlap(me.get("bounds"), w.get("bounds"))
                and (w.get("app_name"), None) not in SHELL_WINDOWS and (w.get("app_name"), w.get("title")) not in SHELL_WINDOWS]

    def check_value(self, arg):
        """value-prefix-check: the focused window's top element of `role` (the shallowest; exactly one at that depth)
        has a value, as the driver reports it, that starts with `prefix`, compared as written. Sends nothing; waits
        up to `timeout` for a page that is still loading, then stops the steps after it (D1-D3)."""
        if arg.get("address_bar"):
            return self.check_address_bar(arg)
        role, prefix, want_id = arg["role"], arg["prefix"], arg.get("id")
        end = time.time() + float(arg.get("timeout", self.wait_default()))
        while True:
            self.snapshot()
            vals = {e.get("element_index"): e.get("value") for e in self.elements if e.get("value") is not None}
            found = []
            for line in self.tree.splitlines():
                n = parse(line)
                if n and n[1] == role and (want_id is None or (re.search(r"\bid=(\S+?)[\] ]", line) or [None, None])[1] == want_id):
                    m, idx = VALUE.search(line), re.search(r"\[(\d+)\] ", line)
                    v = vals.get(int(idx.group(1))) if idx and int(idx.group(1)) in vals else \
                        (re.sub(r'\\(.)', r"\1", m.group(1)) if m else None)
                    found.append((n[0], v))
            top = [v for d, v in found if d == min(d for d, _ in found)] if found else []
            if len(top) == 1 and isinstance(top[0], str) and top[0].startswith(prefix):
                logger.info("check_value: the top %s of %r starts with %r", role, self.title, prefix)
                return
            if not top:
                why = f"no {role}" + (f" with id {want_id!r}" if want_id else "") + f" is in {self.title!r}"
            elif len(top) > 1:
                why = f"{len(top)} {role} elements are at the top of {self.title!r}, so which one is the page is not known"
            elif top[0] is None:
                why = f"the top {role} of {self.title!r} reports no value"
            else:
                shown = top[0][:len(prefix) + 24] + ("…" if len(top[0]) > len(prefix) + 24 else "")
                why = f"the top {role} of {self.title!r} has the value {shown!r}, which does not start with {prefix!r}"
            if time.time() > end:
                raise WrongValue(f"check_value: {why}, {WRONG_VALUE_END}")
            time.sleep(0.4)

    def check_address_bar(self, arg):
        """mac-address-bar: the focused window's one Edit outside every page (the browser's address bar) has a value
        that starts with `prefix`, the scheme left out when the bar shows none (D1-D2). Sends nothing; waits like
        check_value, then stops the steps after it."""
        prefix = arg["prefix"]
        end = time.time() + float(arg.get("timeout", self.wait_default()))
        while True:
            self.snapshot()
            vals = {e.get("element_index"): e.get("value") for e in self.elements}
            tvals = {}
            for line in self.tree.splitlines():
                idx, m = re.search(r"\[(\d+)\] ", line), VALUE.search(line)
                if idx and m:
                    tvals[int(idx.group(1))] = re.sub(r'\\(.)', r"\1", m.group(1))
            bars = address_bars(self.tree)
            v = (vals.get(bars[0]) if vals.get(bars[0]) is not None else tvals.get(bars[0])) if len(bars) == 1 else None
            if isinstance(v, str) and address_matches(v, prefix):
                logger.info("check_value: the address bar of %r starts with %r%s", self.title, prefix,
                            "" if SCHEME.match(v) else " (compared without the scheme: the bar shows none)")
                return
            if not bars:
                why = f"no address bar (an Edit outside the page) is in {self.title!r}"
            elif len(bars) > 1:
                why = f"{len(bars)} Edit elements are outside the page in {self.title!r}, so which one is the address bar is not known"
            elif v is None:
                why = f"the address bar of {self.title!r} reports no value"
            else:
                shown = v[:len(prefix) + 24] + ("…" if len(v) > len(prefix) + 24 else "")
                why = f"the address bar of {self.title!r} shows {shown!r}, which does not start with {prefix!r}"
            if time.time() > end:
                raise WrongValue(f"check_value: {why}, {WRONG_VALUE_END}")
            time.sleep(0.4)

    def check_table(self, arg):
        """Compare a grid in the window with a file, row by row (data-driven-import)."""
        key = arg["key"]
        columns = arg["columns"] if isinstance(arg["columns"], dict) else {c: c for c in arg["columns"]}
        headers, want = read_rows(arg["file"])
        if not want:
            raise OutcomeFailed(f"check_table: {arg['file']!r} has no data rows, so there is nothing to check")
        missing = [c for c in [arg.get("file_key") or key, *columns.values()] if c not in headers]
        if missing:
            raise ValueError(f"check_table: {arg['file']} has no column {missing[0]!r}; it has {headers}")
        sc, _ = self.cua.call("list_windows", {})
        bounds = next((w.get("bounds") for w in sc.get("windows", []) if w.get("window_id") == self.win["window_id"]),
                      None) or {"x": 0, "y": 0}
        def grid():
            self.snapshot()
            t = [t for t in read_tables(self.tree) if key in t["headers"] and all(c in t["headers"] for c in columns)]
            return on_screen_table(t, self.elements, bounds)
        # a grid that is reloading (right after an import, measured) shows its headers and rows without values
        # for a moment: wait until a row carries its key
        end = time.time() + float(arg.get("timeout", 15))
        while not ((table := grid()) and any(r.get(key) for r in table["rows"])) and self.busy_wait(end):
            time.sleep(1.0)
        if not table:
            raise AssertionError(f"check_table: no table in {self.title!r} has the columns {[key, *columns]}")
        if not any(r.get(key) for r in table["rows"]):
            raise AssertionError(f"check_table: the table in {self.title!r} shows no {key!r} values within "
                                 f"{float(arg.get('timeout', 15)):g} s (still loading?)")
        # A grid reports only the rows it has loaded (about a screenful, measured): page down through it,
        # keeping every row by its key, until the file's rows are all seen or a page brings nothing new.
        rows = {r[key].strip(): r for r in table["rows"] if r.get(key)}
        wanted = {str(r.get(arg.get("file_key") or key, "")).strip() for r in want}
        # The grid may stand anywhere (measured: left at its last page by an earlier check), so it is paged UP
        # first, then down, each way until a page brings no new row.
        pages = 0
        for direction in ("up", "down"):
            while not wanted <= rows.keys() and pages < arg.get("max_pages", 40):
                at = self.grid_point()
                if at is None:
                    break
                # the scroll lands at a screen point: the window must be on top there, or another program's
                # window scrolls instead and the rows "are not in the grid" (measured: a chat window over it)
                self.raise_for_input()
                self.cua.call("scroll", {**self.win, "direction": direction, "by": "page", "amount": 1,
                                         "delivery_mode": "foreground", "x": at[0], "y": at[1]})
                pages += 1
                t = grid()
                new = {r[key].strip(): r for r in (t or {}).get("rows", []) if r.get(key)}
                if not new.keys() - rows.keys():
                    break
                rows.update(new)
        table = {"headers": table["headers"], "rows": list(rows.values())}
        problems = compare_table(table, want, key, columns, arg.get("file_key"))
        self.checks.append({"file": os.path.basename(arg["file"]), "rows": len(want), "columns": list(columns),
                            "grid_rows": len(rows), "pages": pages, "mismatches": problems})
        if problems:
            raise AssertionError(f"check_table: {len(problems)} problem(s) in {len(want)} rows: " + "; ".join(problems[:12]))
        logger.info("check_table: %d rows x %d columns match %s", len(want), len(columns), os.path.basename(arg["file"]))

    def raise_for_input(self):
        """Bring the focused window to the top before input aimed at a screen point; fail, naming the window
        on top, when another program's window still covers it."""
        try:
            self.front = self.cua.call("bring_to_front", dict(self.win))[0]
        except (CallBlocked, RuntimeError) as e:
            logger.warning("bring_to_front of %r before pointer input: %s", self.title, e)
        cover = self.covering(self.cua.call("list_windows", {})[0].get("windows", []))
        if cover:
            raise AssertionError(f"{self.title!r} is covered by {', '.join(cover)}; input aimed at the screen would "
                                 "land there, so nothing was sent")

    def grid_point(self):
        """A window-local point inside the grid's rows, for scrolling it (the middle of a row element)."""
        sc, _ = self.cua.call("list_windows", {})
        w = next((w for w in sc.get("windows", []) if w.get("window_id") == self.win["window_id"]), None)
        b = (w or {}).get("bounds") or {"x": 0, "y": 0}
        rows = first_grid_rows(self.elements, b)
        if not rows:
            return None
        f = rows[len(rows) // 2]["frame"]
        return int(f["x"] + f["w"] / 2 - b["x"]), int(f["y"] + f["h"] / 2 - b["y"])

    def check_front(self, title):
        """`into`: the topmost real window must be the named one (data-driven-import), so foreground input
        cannot land elsewhere. Read from the window list only: the dialog's own UI Automation may not answer.
        macOS (macos-target D5): the named window is raised and the driver's verdict decides; returns its ids,
        which the input then goes to."""
        sc, _ = self.cua.call("list_windows", {})
        if self.mac:
            w = next((w for w in sc.get("windows", []) if w.get("title") == title and w.get("on_current_space", True)), None)
            if not w:
                raise AssertionError(f"into {title!r}: no window has that title; nothing was sent")
            ids = {"pid": w["pid"], "window_id": w["window_id"]}
            end, front = time.time() + 3.0, None
            while True:
                try:
                    r, _ = self.cua.call("bring_to_front", ids)
                    if front_ok(r, w["window_id"]):
                        return ids
                except RuntimeError as e:     # e.g. "not verified": the agent cursor's own window sits on top
                    logger.debug("into %r: bring_to_front: %s", title, str(e)[:200])
                # mac-file-dialog D1: the system's own window list decides, the agent cursor's window skipped
                front = mac_front(self.cua.host, self.cua.audit)
                if front and front.get("window_id") == w["window_id"]:
                    logger.info("into %r: in front by the system's window list (the driver could not verify it)", title)
                    return ids
                if time.time() > end:
                    break
                time.sleep(0.4)
            top = next((x for x in sc.get("windows", []) if x.get("window_id") == (front or {}).get("window_id")), front or {})
            raise AssertionError(f"into {title!r}: the window in front is \"{top.get('title', '?')}\" "
                                 f"({top.get('app_name') or top.get('app')}); nothing was sent")
        wins = [w for w in sc.get("windows", []) if w.get("is_on_screen") and not w.get("minimized")
                and (w.get("app_name"), None) not in SHELL_WINDOWS and (w.get("app_name"), w.get("title")) not in SHELL_WINDOWS]
        top = max(wins, key=lambda w: w.get("z_index") or -1, default=None)
        if not top or top.get("title") != title:
            front = f'"{top.get("title")}" ({top.get("app_name")})' if top else "nothing"
            raise AssertionError(f"into {title!r}: the window in front is {front}; nothing was sent")

    def check_covered(self, windows):
        """A run stops when another program covers its window; act and look only warn."""
        cover = self.covering(windows)
        if not cover:
            return
        logger.warning("window %r is covered by %s", self.title, ", ".join(cover))
        if self.expected is not None:
            raise AssertionError(f"window {self.title!r} is covered by another program's window: {', '.join(cover)}; "
                                 "close it, then run again")

    def process_windows(self, keep=False):
        return {(w.get("window_id"), w.get("title"), w.get("is_on_screen"), w.get("minimized"))
                for w in self.window_list(keep) if w.get("pid") == self.win["pid"]}

    def into_view(self, e, a, what):
        """click-offscreen D1, D2: a web element outside the window is scrolled to before the click (Chromium's
        element click does nothing there, measured); returns the element as read again, inside the window."""
        W, H = getattr(self, "shot", (None, None))
        for attempt in range(OFFSCREEN_SCROLLS + 1):
            f = e.get("screenshot_frame") or {}
            if not (e.get("in_web_content") and f and W and H):
                return e
            cx, cy = f["x"] + f["w"] / 2, f["y"] + f["h"] / 2
            dy = cy - H / 2 if not 0 <= cy < H else 0
            dx = cx - W / 2 if not dy and not 0 <= cx < W else 0
            if not (dx or dy):
                if attempt:
                    logger.info("%s: in view after %d scroll(s)", what, attempt)
                return e
            if attempt == OFFSCREEN_SCROLLS:
                break
            d = dy or dx
            args = {**self.win, "direction": ("down" if d > 0 else "up") if dy else ("right" if d > 0 else "left"),
                    "amount": min(50, max(1, round(abs(d) / 100))), "by": "line",
                    "x": round(min(max(cx, 10), W - 10)), "y": round(H / 2)}
            logger.info("%s is outside the window (centre %.0f,%.0f; the window shows %sx%s): scrolling %s %d",
                        what, cx, cy, W, H, args["direction"], args["amount"])
            try:
                self.cua.call("scroll", args)
            except RuntimeError as ex:
                if "background_unavailable" not in str(ex) and "Background delivery is not available" not in str(ex):
                    raise
                self.cua.call("scroll", {**args, "delivery_mode": "foreground"})
            time.sleep(0.3)
            again = self.pick(a, 3.0, enabled_only=True)
            if not again:
                raise RuntimeError(f"click: {what} went away while scrolling to it")
            e = again
        raise RuntimeError(f"click: {what} is outside the window (at {cx:.0f},{cy:.0f}; the window shows 0-{W} x 0-{H}) "
                           f"and {OFFSCREEN_SCROLLS} scrolls did not bring it in; scroll to it first, or Tab onto it "
                           "and press Enter")

    def glide_to(self, e, what):
        """person-cursor D2: the real pointer to the element's centre first; the click does not depend on it."""
        f = e.get("frame") or {}
        if not f:
            logger.warning("%s: no frame, so the pointer stays where it is", what)
            return
        try:
            pointer_glide(self.cua.host, f["x"] + f["w"] / 2, f["y"] + f["h"] / 2, self.glide_ms)
        except Exception as ex:
            logger.warning("%s: the pointer glide failed (%s); clicking anyway", what, ex)

    def type_like_a_person(self, text, cps, secret=False):
        """At about `cps` characters a second by the clock (file-outcome-and-typing D2): each call sends what is
        due by then, so a slow driver call (0.3 s measured) sends a few characters at once instead of slowing
        the pace; a little jitter keeps it from looking mechanical."""
        t0, sent = time.time(), 0
        while sent < len(text):
            due = int((time.time() - t0) * cps) + 1
            n = max(1, min(due - sent, len(text) - sent))
            self.cua.call("type_text", {**self.win, "text": text[sent:sent + n], "delivery_mode": "foreground"},
                          secret=secret)
            sent += n
            ahead = sent / cps - (time.time() - t0)
            if ahead > 0:
                time.sleep(ahead * random.uniform(0.8, 1.2))

    def signature(self, keep=False):
        """What an action may change (D2): the window's tree without element indices, and its process's
        windows. Takes the windows now and the tree from the last snapshot."""
        return shape(self.tree), frozenset(self.process_windows(keep))

    def in_dialog(self, e):
        """The title of the dialog the element sits in (D2): a nested Window node of the tree, or the focused
        window itself when a bigger window of its process was open when it was focused. None otherwise."""
        lines = self.tree.splitlines()
        at = next((i for i, l in enumerate(lines) if f"[{e.get('element_index')}] " in l), None)
        if at is not None:
            depth = len(lines[at]) - len(lines[at].lstrip())
            for l in reversed(lines[:at]):
                n = parse(l)
                if n and n[0] < depth:
                    depth = n[0]
                    if n[1] == "Window" and n[0] > 0:
                        return n[2] or "(untitled dialog)"
        return self.title if self.secondary else None

    def type_text(self, text, chunk=None, secret=False):
        """Type into the focused window in one driver call, or in `chunk`-character calls with a short pause
        between (type-verify-whole: a long text in one call lost a keystroke, measured 2026-11-13)."""
        n = int(chunk or 0)
        if chunk is not None and n < 1:
            raise ValueError(f"type: chunk must be a positive number of characters, not {chunk!r}")
        parts = [text[i:i + n] for i in range(0, len(text), n)] if n else [text]
        for i, part in enumerate(parts):
            if i:
                time.sleep(TYPE_CHUNK_PAUSE)
            self.cua.call("type_text", {**self.win, "text": part, "delivery_mode": "foreground"}, secret=secret)

    def check_effect(self, before, what, close=None, text=None):
        """Poll until the action shows (D2, D3): the focused window gone; for a close-type click, the dialog
        `close` gone or a new window of the process (a confirmation); for typed `text`, the text in the window;
        otherwise any change of the signature."""
        end, changed = time.time() + EFFECT_WAIT, False
        while True:
            wins = self.process_windows()
            if self.win["window_id"] not in {w[0] for w in wins}:
                logger.info("%s: the window %r closed", what, self.title)
                return
            new = sorted(w[1] or "(untitled)" for w in wins if w[0] not in {b[0] for b in before[1]})
            if close is not None and new:
                logger.info("%s: %r is still open, and it opened %s", what, close, ", ".join(map(repr, new)))
                return
            self.snapshot()
            changed = (shape(self.tree), frozenset(wins)) != before
            if close is not None:
                done = close != self.title and not any(
                    n and n[1] == "Window" and n[0] > 0 and (n[2] or "(untitled dialog)") == close
                    for n in map(parse, self.tree.splitlines()))
            elif text is not None:
                done = typed_shows(text, self.tree)
            else:
                done = changed
            if done:
                return
            if time.time() > end:
                break
            time.sleep(0.3)
        if text is not None and (other := typed_like(text, self.tree)) is not None:
            raise TypedOther(other)
        if text is not None and changed:
            logger.warning("%s: the window changed, but the typed text is not readable in it", what)
            return
        need = f"the dialog {close!r} is still open" if close is not None else \
            "the text does not show and nothing changed" if text is not None else "nothing changed"
        raise NoEffect(f"no effect: {what}: {need} after {EFFECT_WAIT:.1f} s (add `effect: none` if that is right)")

    def find(self, label, role=None, prefix=False, nth=1, enabled_only=False, id=None, field=None):
        """The `nth` element (1-based, negative from the end, in tree order) matching role, label, automation id
        and caption (field-selectors); a key left as None does not filter."""
        hits = select(self.elements, self.tree, label, role, prefix, id, field)
        hits = [e for e in hits if not (enabled_only and e.get("enabled") is False)]
        i = nth - 1 if nth > 0 else len(hits) + nth
        return hits[i] if 0 <= i < len(hits) else None

    def busy_wait(self, end):
        """Past the step's own timeout, a busy program (an empty partial tree) gets up to BUSY_WAIT more."""
        if time.time() <= end:
            return True
        if getattr(self, "busy", False) and time.time() <= end + BUSY_WAIT:
            if not getattr(self, "busy_logged", False):
                logger.warning("%r answers with an empty tree (busy); waiting up to %.0f s more", self.title, BUSY_WAIT)
                self.busy_logged = True
            return True
        self.busy_logged = False
        return False

    def answer_prompts(self):
        """prompt-answers: run the steps of every tape answer whose `when` is in the window just read. True when
        one ran, so the caller reads the window again before deciding anything."""
        if getattr(self, "answering", False) or not getattr(self, "answers", None):
            return False             # (selftests build bare Runners)
        ran = False
        for h in self.answers:
            w = h["when"]
            here = self.find(w.get("label"), w.get("role"), w.get("prefix", False), w.get("nth", 1),
                             id=w.get("id"), field=w.get("field")) is not None
            if not here:
                h["seen"] = False           # once: false fires again only after its prompt went away
                continue
            if h["seen"] or (h["fired"] and h["once"]):
                continue
            logger.info("answering %r: %s is on screen", h["name"], sel_name(w))
            self.answering, h["seen"] = True, True
            try:
                for st in h["steps"]:
                    self.step(st)
            except Exception as e:
                raise OutcomeFailed(f"answering {h['name']!r}: {e}") from e
            finally:
                self.answering = False
            h["fired"] = True
            at = round(time.time() - self.t_rec, 1) if self.t_rec else None
            self.answered.append({"name": h["name"], "at": time.strftime("%H:%M:%S"), "video_s": at})
            ran = True
        if ran:
            self.snapshot()
        return ran

    def wait_for(self, label, role=None, timeout=8.0, prefix=False, nth=1, enabled_only=False, id=None, field=None,
                 reuse=False):
        """The element, read until it is there or the timeout; with `reuse`, the first round looks in the tree read
        since the last action when it is kept (agent-efficiency D3)."""
        end = time.time() + timeout
        while True:
            if not (reuse and self.kept(getattr(self, "read_mark", None))):
                self.snapshot()
            reuse = False
            self.answer_prompts()
            e = self.find(label, role, prefix, nth, enabled_only, id, field)
            if e or not self.busy_wait(end):
                return e
            time.sleep(0.4)

    def wait_gone(self, label, role=None, timeout=8.0, prefix=False, nth=1, id=None, field=None):
        """True once no element matches (design D5 of runner-robustness); an empty tree of a busy program is not
        "gone"."""
        end = time.time() + timeout
        while True:
            self.snapshot()
            self.answer_prompts()
            gone = not getattr(self, "busy", False) and not self.find(label, role, prefix, nth, id=id, field=field)
            if gone or not self.busy_wait(end):
                return gone
            time.sleep(0.4)

    def pick(self, a, timeout=8.0, enabled_only=False, reuse=False):
        """wait_for with a step's selector dict. unique-selector: with `unique: true`, a second match fails the step
        instead of the first in tree order being taken."""
        e = self.wait_for(a.get("label"), a.get("role"), timeout, a.get("prefix", False), a.get("nth", 1),
                          enabled_only, a.get("id"), a.get("field"), reuse)
        if e and a.get("password") and not is_password(e):      # driver-054 D5
            raise NotPassword(f"{sel_name(a)!r}: not reported as a password field, so nothing was sent")
        if e and a.get("unique"):
            hits = [x for x in select(self.elements, self.tree, a.get("label"), a.get("role"), a.get("prefix", False),
                                      a.get("id"), a.get("field")) if not (enabled_only and x.get("enabled") is False)]
            if len(hits) > 1:
                raise AmbiguousElement(f"{len(hits)} {'enabled ' if enabled_only else ''}elements match "
                                       f"{sel_name(a)!r}; `unique: true` needs exactly one, so nothing was sent")
        return e

    def nearest_hint(self, a):
        """agent-efficiency D1: the end of a not-found error, naming the window's closest labels."""
        near = nearest_labels(getattr(self, "tree", "") or "", a.get("label"), a.get("role"))
        return f"; nearest: {', '.join(near)}" if near else ""

    def focus(self, title):
        # a window that is still opening, or whose title changes a moment after typing (a form named after the
        # record: "Ügyfél" → "Ügyfél - <name>"), is waited for (measured: a rehearsal failed on exactly that)
        want, start = title, time.time()
        end = start + float(want.get("timeout", FOCUS_WAIT) if isinstance(want, dict) else FOCUS_WAIT)
        locked = None
        app = want.get("app") if isinstance(want, dict) else None
        ours = lambda w: not app or app_is(w, app)   # focus-app: {title, app}: the title AND the program
        while True:
            sc, _ = self.cua.call("list_windows", {})
            title = want
            if isinstance(want, dict) and want.get("prefix") and want.get("suffix"):
                raise ValueError("focus: `prefix: true` and `suffix: true` contradict each other")
            if isinstance(want, dict) and (want.get("prefix") or want.get("suffix")):
                # {title: "Accounting", prefix: true}: the rest varies; {title: " - Google Chrome - Demo", suffix: true}:
                # the front varies, the program and its profile name end the title (value-prefix-check D4)
                pre = want["title"]
                fits = (lambda t: t.startswith(pre)) if want.get("prefix") else (lambda t: t.endswith(pre))
                title = next((w.get("title") for w in sc.get("windows", []) if fits(w.get("title") or "")
                              and w.get("is_on_screen", True) and ours(w)), pre)
            elif isinstance(want, dict):         # focus-app: without `prefix: true` the title is exact, as a string's
                title = want.get("title")
            wid = want.get("window_id") if isinstance(want, dict) else None
            if wid is not None:                  # focus-window-id: one of several same-titled windows, by its id
                byid = next((w for w in sc.get("windows", []) if str(w.get("window_id")) == str(wid)), None)
                if byid and title is not None and not window_fits(want, byid.get("title") or ""):
                    raise RuntimeError(f"no window titled {title!r} with id {wid}: window {wid} is titled "
                                       f"{byid.get('title')!r}")
                if byid is None and time.time() > end:
                    raise RuntimeError(f"no window titled {title!r} with id {wid}: no window has that id"
                                       if title is not None else f"no window titled with id {wid}: no window has that id")
                title = byid.get("title") if byid else title
            wins = [w for w in sc.get("windows", []) if w.get("title") == title and ours(w)
                    and (wid is None or str(w.get("window_id")) == str(wid))]
            wins.sort(key=lambda w: not w.get("on_current_space", True))      # macOS: this Space's window first
            w = next((w for w in wins if not w.get("minimized")), None) or (wins[0] if wins else None)
            if not w and self.mac and locked is None:
                locked = screen_locked(self.cua.host)      # macos-target D9: every window list is empty; no wait
            if w or locked or time.time() > end:
                break
            time.sleep(0.4)
        if not w:
            if locked:
                raise RuntimeError(f"no window titled {title!r}: the screen is locked; unlock it "
                                   "(docs/macos-setup.md step 5)")
            if app:
                others = sorted({x.get("app_name") or "?" for x in sc.get("windows", []) if x.get("title") == title})
                raise RuntimeError(f"no window titled {title!r} of the program {app!r} (waited {end - start:.0f} s)"
                                   + (f"; that title belongs to {', '.join(others)}" if others else ""))
            raise RuntimeError(f"no window titled {title!r} (waited {end - start:.0f} s)")
        self.win, self.title = {"pid": w["pid"], "window_id": w["window_id"]}, title
        self.same_title = [x for x in sc.get("windows", []) if x.get("title") == title and ours(x)
                           and x.get("window_id") != w["window_id"]]
        if self.same_title:               # focus-window-id: say which one was taken, and which were not
            logger.warning("%d other windows are titled %r too (%s); window %s taken, `window_id` picks another",
                           len(self.same_title), title, same_title_ids(self.same_title), w["window_id"])
        self.app = w.get("app_name") or w.get("app") or ""
        self.baseline = {x.get("window_id") for x in sc.get("windows", []) if x.get("pid") == w["pid"]}
        area = lambda x: (x.get("bounds") or {}).get("width", 0) * (x.get("bounds") or {}).get("height", 0)
        self.secondary = any(area(x) > area(w) for x in sc.get("windows", [])
                             if x.get("pid") == w["pid"] and x.get("window_id") != w["window_id"])
        self.dirty = True        # a new window: the next dialog check needs its own snapshot (measured)
        self.blocked_by = None
        try:
            self.front = self.cua.call("bring_to_front", {"pid": w["pid"], "window_id": w["window_id"]})[0]
        except CallBlocked:
            # step-outcome-check: a modal window of the program holds it; its tree is still readable, so `look`
            # still works (it is what clears a stuck state), and an action names the window in front itself
            self.blocked_by = self.describe_front({"ids": self.baseline})
            logger.warning("window %r could not be brought to the front: %s", title, self.blocked_by)
        except RuntimeError as e:
            if self.mac and MAC_FRONT_UNVERIFIED in str(e):
                # mac-unverified-front D1: the tree still answers through accessibility, so `look` reads it (and
                # clears a stuck state); keys and open_file check the front window themselves
                self.blocked_by = self.mac_holder(w, str(e))
                logger.warning("window %r (pid %s) is raised but macOS did not confirm it in front: %s",
                               title, w["pid"], self.blocked_by)
            elif FOREGROUND_REFUSED in str(e):
                # driver-autostart: UI Automation still reaches the window; a step that needs the focus fails itself
                logger.warning("window %r (pid %s) is raised but Windows kept the foreground elsewhere; continuing",
                               title, w["pid"])
            else:
                raise
        self.drop_kept()
        self.check_covered(self.window_list())   # after bring_to_front; kept for the step that follows (D3)
        if w.get("minimized"):
            # runner-robustness D1: bring_to_front restores it at its previous frame
            logger.warning("window %r (pid %s) was minimised; restored it", title, w["pid"])

    def tidy(self, arg):
        """Only the programs the scene needs (scene-tidy): a window is kept, minimised or closed. Closing is the way
        a person closes (D1): Cmd+Q on macOS, Alt+F4 per window on Windows; minimising is Cmd+M / Win+Down (D5).
        The driver's host and remote access are minimised, never closed; a minimised window is left (D4). A
        question a program asks stops the step, quoted and unanswered (D3); nothing is force-killed."""
        a = arg if isinstance(arg, dict) else {"keep": arg}
        keep, mini = list(a.get("keep") or []), list(a.get("minimize") or [])
        timeout = float(a.get("timeout", TIDY_WAIT))
        mine = own_pids() if self.cua.host == "local" else set()
        host_of_driver = driver_pids(self.cua.host)      # D4: read first; unreadable means nothing is touched
        cmdlines = {}
        def cmdline(pid):
            if pid not in cmdlines:
                cmdlines[pid] = process_cmdline(self.cua.host, pid)
            return cmdlines[pid]
        self.tidied = {"closed": [], "minimised": [], "left": []}
        no_close = TARGET_TIDY.get(self.cua.host) == "minimize"
        if self.mac and not no_close:
            self.answer_stale_prompts()
        wins = self.cua.call("list_windows", {})[0].get("windows", [])
        plan = {}                          # pid -> (program, [(window, "keep" | "min:<why>" | "close" | "left:<why>")])
        for w in wins:
            app = w.get("app_name") or ""
            if not w.get("title") or (app, None) in SHELL_WINDOWS or (app, w.get("title")) in SHELL_WINDOWS \
                    or app in SYSTEM_APPS:
                continue
            off = w.get("minimized") or (self.mac and w.get("is_on_screen") is False)
            if app in PROMPT_APPS:              # D7: a macOS permission prompt was handled before this pass
                handled = self.mac and app == "universalAccessAuthWarn" and w.get("title") in MAC_PROMPTS
                what = "left:a system prompt" if w.get("is_on_screen") and not handled else None
            elif off:
                what = "left:already minimised"
            elif any(tidy_match(w, e, cmdline) for e in mini):        # D5: minimise wins over keep
                what = "min:asked"
            elif w.get("pid") in mine or any(tidy_match(w, e, cmdline) for e in keep):
                what = "keep"
            elif w.get("pid") in host_of_driver:
                what = "min:it hosts the driver"
            elif any(app_is(w, r, prefix=True) for r in REMOTE_APPS):
                what = "min:remote access"
            elif no_close:
                what = "min:the target's profile says tidy: minimize"     # tidy-minimize-only D2
            else:
                what = "close"
            if what:
                plan.setdefault(w["pid"], (app, []))[1].append((w, what))
        for pid, (app, items) in plan.items():
            if self.mac and any(x[1] == "close" for x in items) and any(x[1] != "close" for x in items):
                # Cmd+Q would take the program's other windows with it: minimise these instead
                items[:] = [(w, "min:its program has a window that stays" if what == "close" else what) for w, what in items]
            for w, what in items:
                if what.startswith("left:"):
                    self.tidied["left"].append(f'"{w["title"]}" ({app}: {what[5:]})')
                elif what.startswith("min:"):
                    self.minimise_window(app, w, what[4:])
                    self.tidied["minimised"].append(f'"{w["title"]}" ({app}: {what[4:]})')
            closing = [w for w, what in items if what == "close"]
            if closing and self.mac:
                self.close_program(app, pid, closing[0], ["cmd", "q"], timeout, False)
                self.tidied["closed"].append(app)
            elif closing:
                for w in closing:
                    self.close_program(app, pid, w, ["alt", "f4"], timeout, True)
                self.tidied["closed"].append(app)
        if self.tidied["left"]:
            logger.warning("tidy: left as they are: %s", ", ".join(self.tidied["left"]))
        logger.info("tidy: closed %s; minimised %s; kept %s", ", ".join(self.tidied["closed"]) or "nothing",
                    ", ".join(self.tidied["minimised"]) or "nothing", ", ".join(map(str, keep)) or "nothing")

    def answer_stale_prompts(self):
        """scene-tidy D7: a macOS permission prompt for a permission the driver already has is stale (it stays on
        screen after the grant, measured). It is closed the way a person would, with "Open System Settings", and
        System Settings then closes with the rest. A prompt for a permission not granted, or for another program,
        is a person's decision: it is left, with what to turn on and where."""
        prompts = [w for w in self.cua.call("list_windows", {})[0].get("windows", [])
                   if w.get("app_name") == "universalAccessAuthWarn" and w.get("is_on_screen") and w.get("title") in MAC_PROMPTS]
        if not prompts:
            return
        granted = mac_permissions_granted(self.cua.host)
        for w in prompts:
            perm, pane = MAC_PROMPTS[w["title"]]
            ids = {"pid": w["pid"], "window_id": w["window_id"]}
            sc, text = self.cua.call("get_window_state", ids)
            asks = re.search(r'“([^”]+)”|"([^"]+)" would like', " ".join(mac_ocr(self.cua, w)))
            who = (asks.group(1) or asks.group(2)) if asks else "?"
            if who.replace(" ", "").lower() != "cuadriver" or not granted.get(perm):
                self.tidied["left"].append(f'"{w["title"]}" (macOS asks for {perm} for {who}: '
                                           f'{permission_howto(who, pane)})')
                continue
            button = next((e for e in sc.get("elements") or [] if e.get("label") == "Open System Settings"), None)
            if not button:
                self.tidied["left"].append(f'"{w["title"]}" (a stale prompt for {perm}, but it has no "Open System Settings")')
                continue
            self.cua.call("click", {**ids, "element_token": button["element_token"]})
            logger.info("tidy: closed a stale %s prompt for CuaDriver (already granted) with Open System Settings", perm)
            self.tidied["closed"].append(f"a stale {perm} prompt")
        time.sleep(2.0)                    # System Settings opens; the main pass closes it

    def raise_exact(self, app, w):
        """bring_to_front, then make sure that exact window is in front before any key is sent (scene-tidy D6): an
        Alt+F4 that lands on the desktop opens Windows' shutdown dialog."""
        ids = {"pid": w["pid"], "window_id": w["window_id"]}
        try:
            r, _ = self.cua.call("bring_to_front", ids)
        except (CallBlocked, RuntimeError) as e:
            raise OutcomeFailed(f"tidy: {app}'s window {w.get('title')!r} could not be brought to the front ({e}); "
                                "nothing was sent to it") from None
        if self.mac:
            ok = front_ok(r, w["window_id"])
        else:
            on = [x for x in self.cua.call("list_windows", {})[0].get("windows", []) if x.get("is_on_screen", True)
                  and not x.get("minimized") and (x.get("app_name"), None) not in SHELL_WINDOWS
                  and (x.get("app_name"), x.get("title")) not in SHELL_WINDOWS and x.get("title")]
            top = max(on, key=lambda x: x.get("z_index") or -1, default={})
            ok = top.get("window_id") == w["window_id"]
        if not ok:
            raise OutcomeFailed(f"tidy: {app}'s window {w.get('title')!r} is not in front after bring_to_front; "
                                "nothing was sent to it")
        return ids

    def minimise_window(self, app, w, why):
        """Cmd+M (macOS) or Win+Down until Windows reports it minimised (a maximised window restores first)."""
        ids = self.raise_exact(app, w)
        for _ in range(1 if self.mac else 3):
            self.cua.call("hotkey", {**ids, "keys": ["cmd", "m"] if self.mac else ["win", "down"], "delivery_mode": "foreground"})
            end = time.time() + 2.0
            while time.time() < end:
                x = next((x for x in self.cua.call("list_windows", {})[0].get("windows", []) if x.get("window_id") == w["window_id"]), None)
                if x is None or (x.get("is_on_screen") is False if self.mac else x.get("minimized")):
                    logger.info("tidy: minimised %r (%s: %s)", w.get("title"), app, why)
                    return
                time.sleep(0.3)
        raise OutcomeFailed(f"tidy: {app}'s window {w.get('title')!r} did not minimise ({why})")

    def close_program(self, app, pid, w, keys, timeout, window_only):
        """Close one program (macOS) or one window (Windows) with its own shortcut; wait until it is gone."""
        mine = lambda: [x for x in self.cua.call("list_windows", {})[0].get("windows", []) if x.get("pid") == pid]
        before = {x.get("window_id") for x in mine()}
        ids = self.raise_exact(app, w)
        self.cua.call("hotkey", {**ids, "keys": keys, "delivery_mode": "foreground"})
        end = time.time() + timeout
        while True:
            now = mine()
            if (w["window_id"] not in {x.get("window_id") for x in now}) if window_only else not [x for x in now if x.get("title")]:
                logger.info("tidy: %s %s", "closed" if window_only else "quit", f"{w.get('title')!r} ({app})" if window_only else app)
                return
            new = [x for x in now if x.get("window_id") not in before]
            if new or time.time() > end:
                break
            time.sleep(0.4)
        # D3: what it asks, quoted; a sheet sits inside the window, an alert is a window of its own
        ask = new[0] if new else next((x for x in now if x.get("window_id") == w["window_id"]), w)
        text, words = self.read_window(ask)
        dialogs = [n[2] for n in map(parse, text.splitlines()) if n and n[1] == "Window" and n[0] > 0 and n[2]]
        buttons = [n[2] for n in map(parse, text.splitlines()) if n and n[1] == "Button" and n[2]]
        said = " / ".join(words[:8]) or "(its text is not readable)"
        what = f"it asks in {ask.get('title') or (dialogs[0] if dialogs else '?')!r}: {said}" if (new or dialogs) else \
            f"its window {w.get('title')!r} is still open after {timeout:g} s: {said}"
        raise OutcomeFailed(f"tidy: {app} did not close; {what}" + (f"; its buttons: {', '.join(buttons[:6])}" if buttons else "")
                            + f" (nothing was answered: answer it, keep {app!r}, or minimise it)")

    def mac_open_file(self, arg):
        """A path into a macOS file dialog (mac-file-dialog): the dialog belongs to a system service, so the keys
        are a keyboard's, sent only while the dialog, or a window it opened (the Go-to field is one), is in front
        (D1). Cmd+Shift+G, the path, Return, Return; OCR reads them before each Return, and anything wrong after
        the first key presses Escape, so nothing is chosen that was not read (D2)."""
        dialog = arg.get("dialog", "Open")
        ids = self.check_front(dialog)
        pid, did, host, au = ids["pid"], ids["window_id"], self.cua.host, self.cua.audit
        t = Target(host)
        path = mac_path(t, arg["path"]).rstrip("/") or "/"
        kind = t.sh(f"if [ -d {shlex_quote(path)} ]; then echo dir; elif [ -e {shlex_quote(path)} ]; then echo file; fi").stdout.strip()
        if not kind:                       # before any key: the dialog cannot be shown a place that does not exist
            mac_input(t.host, "key", "escape", audit=self.cua.audit)    # it was in front: Escape chooses nothing
            raise OutcomeFailed(f"opening {arg['path']!r}: there is no such file or folder on the target ({path}); "
                                f"nothing was typed, and Escape closed {dialog!r}")
        is_dir = kind == "dir"
        name = path.split("/")[-1]
        folder = name if is_dir else (path.split("/")[-2] or "/")
        key = lambda k: mac_input(host, "key", k, audit=au)
        mine = lambda: [w for w in self.cua.call("list_windows", {})[0].get("windows", [])
                        if w.get("pid") == pid and w.get("is_on_screen", True)]
        before = {w["window_id"] for w in mine()}
        self.dirty = True

        def ours(wid):                     # the dialog, or a window that opened after it
            return wid == did or wid not in before

        def read():                        # OCR of the dialog and its new windows, per window
            return {w["window_id"]: (w, mac_ocr(self.cua, w)) for w in mine() if ours(w["window_id"])}

        def text(seen):
            return [l.split(" ", 1)[-1] for _, lines in seen.values() for l in lines]

        def in_front():
            f = mac_front(host, au)
            return bool(f and f.get("pid") == pid and ours(f.get("window_id")))

        def give_up(why, seen):
            key("escape")                  # closes the Go-to field, or the dialog
            time.sleep(0.6)
            if any(w.get("window_id") == did for w in mine()):
                key("escape")
            said = " / ".join(text(seen)[:14]) or "(nothing readable)"
            raise OutcomeFailed(f"opening {arg['path']!r}: {why}; Escape closed {dialog!r} without choosing "
                                f"anything. It read: {said}")

        seen = {}
        try:
            key("cmd+shift+g")
            time.sleep(0.8)
            key("cmd+a")
            mac_input(host, "type", "-", stdin=path, audit=au)
            time.sleep(0.6)
            seen = read()
            if not any("/" + name in l for l in text(seen)):
                give_up(f"the path did not show in the dialog's Go-to field (looked for '/{name}')", seen)
            if not in_front():
                give_up("the dialog is no longer in front", seen)
            key("return")
            time.sleep(1.2)
            seen = read()
            if did in seen:
                w, lines = seen[did]
                top = w.get("bounds", {}).get("y", 0) + 110
                if not any(folder.lower() in l.split(" ", 1)[-1].lower() and int(l.split(",")[1].split(" ")[0]) < top
                           for l in lines):
                    give_up(f"the dialog does not show the folder {folder!r} at its top", seen)
                if not in_front():
                    give_up("the dialog is no longer in front", seen)
                key("return")
            end = time.time() + 5.0
            while time.time() < end:
                if not any(w.get("window_id") == did for w in mine()):
                    logger.info("open_file: %r chose %s", dialog, path)
                    return
                time.sleep(0.4)
            give_up("the dialog is still open after Return", read())
        except OutcomeFailed:
            raise
        except Exception as e:             # a helper or driver failure half-way: never leave a half-typed dialog
            logger.warning("open_file: %s; pressing Escape", e)
            give_up(f"it stopped half-way ({e})", seen)

    def set_frame(self, frame):
        """Pin the window's frame (runner-robustness D2); a maximised window is restored first."""
        want = {"x": int(frame.get("x", 0)), "y": int(frame.get("y", 0)),
                "width": int(frame["width"]), "height": int(frame["height"])}
        try:
            self.cua.call("set_window_frame", {**self.win, **want})
        except RuntimeError as e:
            if "maximized" not in str(e) or self.mac:
                raise
            logger.info("window is maximised; restoring it with Win+Down before setting %s", want)
            self.cua.call("hotkey", {**self.win, "keys": ["win", "down"], "delivery_mode": "foreground"})
            time.sleep(0.8)
            self.cua.call("set_window_frame", {**self.win, **want})
        sc, _ = self.cua.call("list_windows", {})
        got = next((w["bounds"] for w in sc.get("windows", []) if w.get("window_id") == self.win["window_id"]), None)
        if not got or [got["x"], got["y"], got["width"], got["height"]] != [want["x"], want["y"], want["width"], want["height"]]:
            raise RuntimeError(f"window frame is {got}, not {want}")
        logger.info("window frame set: %s", want)

    def os_send(self, a, keys, secret=False):
        """Windows' own input into the window titled `a["into"]`: a fraction `at` as before; an anchored `at` is
        resolved here and clicked at its exact point (form-replay D2); `click_wait` between click and keys (D3)."""
        at, wait = a.get("at"), a.get("click_wait", self.click_wait)
        if isinstance(at, dict):
            w, x, y = self.anchored_point(a["into"], at)
            out = os_input(self.cua.host, a["into"], keys or "", self.cua.audit, secret, hwnd=w["window_id"],
                           xy=[x, y], wait=wait)
            if not (out or {}).get("sent"):
                raise AssertionError(f"os input into {a['into']!r}: the point {x},{y} is not on that window "
                                     f"(the window in front is {(out or {}).get('front')!r}); nothing was clicked")
            return out
        return os_input(self.cua.host, a["into"], keys, self.cua.audit, secret, at, wait=wait)

    def mac_at_click(self, a):
        """real-click-policy D1/D2: an `os: true` step with an anchored `at` on macOS: the window raised and in front,
        then one real click through desktape's input helper, aimed at that window, then `click_wait`. The driver is
        not asked to click; desktape's own rules decide (the target's `use:`, the window at the point)."""
        real_click_allowed(self.cua.host, f"real click in {a['into']!r}")      # before the window is raised
        self.check_front(a["into"])
        w, x, y = self.anchored_point(a["into"], a["at"])
        top = mac_real_click(self.cua.host, w, x, y, self.cua.audit)
        logger.info("real click at %d,%d in %r (%s)", x, y, a["into"], top.get("app"))
        self.dirty = True
        wait = a.get("click_wait", self.click_wait)
        time.sleep(0.3 if wait is None else float(wait))       # os-input.ps1's own default, as on Windows

    def anchored_point(self, title, at):
        """form-replay D2: (window, x, y) of an anchored click point, in screen pixels: `{window: centre|left|right,
        dx, dy}` from the window's bounds, `{from: selector, dx, dy}` from the element's frame (one read). A point
        outside the window fails the step without a click."""
        wins = self.cua.call("list_windows", {})[0].get("windows", [])
        mine = self.win["window_id"] if self.win else None
        w = next((x for x in wins if x.get("window_id") == mine and x.get("title") == title), None) or \
            next((x for x in wins if x.get("title") == title and x.get("is_on_screen", True)), None)
        if not w or not w.get("bounds"):
            raise OutcomeFailed(f"at: the window {title!r} is not open")
        b = w["bounds"]
        dx, dy = float(at.get("dx", 0)), float(at.get("dy", 0))
        if "window" in at:
            x = b["x"] + {"left": 0, "centre": b["width"] / 2, "right": b["width"]}[at["window"]] + dx
            y = b["y"] + dy if dy >= 0 else b["y"] + b["height"] + dy
        else:
            if self.win is None or w.get("window_id") != self.win["window_id"]:
                raise OutcomeFailed(f"at: from: needs the tape's window to be {title!r}; focus it first")
            sel = at["from"] if isinstance(at["from"], dict) else {"label": at["from"]}
            e = self.pick(sel, float(sel.get("timeout", self.wait_default())))
            f = (e or {}).get("frame")
            if not f:
                raise OutcomeFailed(f"at: {sel_name(sel)!r} is not in {title!r}{self.nearest_hint(sel)}")
            x, y = f["x"] + dx, f["y"] + dy
        x, y = int(round(x)), int(round(y))
        if not (b["x"] <= x < b["x"] + b["width"] and b["y"] <= y < b["y"] + b["height"]):
            raise OutcomeFailed(f"at: the point {x},{y} lies outside the window {title!r} "
                                f"({b['x']},{b['y']} {b['width']}x{b['height']}); nothing was clicked")
        logger.info("at %s in %r: screen point %d,%d", json.dumps(at, ensure_ascii=False), title, x, y)
        return w, x, y

    def step(self, s):
        """One step; an action is followed by its outcome check (step-outcome-check)."""
        kind, arg = next(iter(s.items()))
        if kind not in ("click", "type", "key", "hotkey", "open_file", "set"):
            return self._step(s)
        exp = arg.get("expect") if isinstance(arg, dict) else None
        what = describe_step(kind, arg)
        before = self.before_action(arg)
        try:
            self._step(s)
        except CallBlocked as cb:
            self.drop_kept()
            raise OutcomeFailed(f"{what} could not be delivered: {self.describe_front(before)} "
                                f"({cb.tool} waited {cb.waited:.1f} s)") from None
        self.drop_kept()          # D3: an action outside the driver's calls (an OS key, a file) is not counted
        a = arg if isinstance(arg, dict) else {}
        typed = arg if kind == "type" and isinstance(arg, str) else a.get("text") if kind == "type" else \
            a.get("value") if kind == "set" else None
        self.after_action(what, exp, before, typed=typed if isinstance(typed, str) and typed.strip() else None)
        if not self.quiet or exp:            # form-replay D1: `settle: off` reads only when the step asks
            self.settle()

    def wait_default(self):
        """tolerant-replay D2: an element wait's default is the tape's patience (8 s for bare Runners)."""
        return float(getattr(self, "patience", 8.0))

    def settle(self, patience=None):
        """tolerant-replay D2: wait until two consecutive reads of the window show the same elements."""
        if self.win is None or not getattr(self, "patience", None):
            return
        # at most SETTLE_MAX: a window that keeps changing (an assistant streaming) is not waited out; the next
        # element wait carries the full patience
        limit = min(float(patience or self.patience), SETTLE_MAX)
        end, last = time.time() + limit, None
        while time.time() < end:
            try:
                self.snapshot()
            except RuntimeError as e:
                # the action closed its own window (a form's „Save and close”, its `closes:` already checked):
                # nothing is left to settle; the next step picks its window (measured, take B rehearsal 1)
                if "No window with window_id" not in str(e):
                    raise
                logger.info("settle: %r closed with the action; nothing to settle", self.title)
                return
            sig = (getattr(self, "busy", False), tuple((e.get("role"), e.get("label")) for e in self.elements))
            if sig == last and not sig[0]:
                return
            last = sig
            time.sleep(0.3)
        logger.debug("%r still changing after %.0f s; going on", self.title, limit)

    def program_windows(self, pid):
        sc, _ = self.cua.call("list_windows", {})
        return [w for w in sc.get("windows", []) if w.get("pid") == pid]

    def before_action(self, arg):
        """What the outcome is measured against: the windows, and the focused window's lines (D2)."""
        wins = self.window_list(keep=True)
        pid = self.win["pid"] if self.win else None
        named = arg.get("into") or arg.get("dialog") if isinstance(arg, dict) else None
        if pid is None and named:
            pid = next((w.get("pid") for w in wins if w.get("title") == named), None)
        lines = None
        if self.win is not None and not named and not self.quiet:     # form-replay D1: no read when quiet
            if self.dirty:
                self.snapshot()
            lines = set(shape(self.tree).splitlines())
        f = ((arg.get("expect") or {}) if isinstance(arg, dict) else {}).get("file")
        return {"ids": {w.get("window_id") for w in wins}, "pid": pid, "lines": lines, "all": wins,
                "file": remote_file_state(self.cua.host, f) if f else None}

    def mac_holder(self, w, error):
        """What may hold the keyboard when macOS did not confirm `w` in front (mac-unverified-front D2): the driver's
        verdict, the program's other windows on screen, the system's front window. Never raises."""
        verdict = error.split("bring_to_front:")[-1].strip().rstrip(".")
        parts = [f"the driver says {verdict!r}"]
        try:
            wins = self.cua.call("list_windows", {})[0].get("windows", [])
            others = [x.get("title") or "(untitled)" for x in wins
                      if x.get("pid") == w["pid"] and x.get("window_id") != w["window_id"] and x.get("is_on_screen")]
            if others:
                parts.append("the program's other windows on screen: " + ", ".join(repr(t) for t in others))
        except Exception as e:
            logger.warning("no window list for the report: %s", e)
            parts.append("the window list did not answer")
        try:
            f = mac_front(self.cua.host, getattr(self.cua, "audit", None))
            if f:
                parts.append(f"the system's front window: {f.get('app')!r} (window {f.get('window_id')})")
        except Exception as e:
            logger.warning("no front window for the report: %s", e)
        return "; ".join(parts) + ". A file panel or a system prompt may hold the keyboard: look at the screen"

    def describe_front(self, before):
        """The window in front, from the window list (it answers when a dialog's UI Automation does not)."""
        try:
            sc, _ = self.cua.call("list_windows", {})
        except Exception as e:
            logger.warning("no window list for the report: %s", e)
            return "the window list did not answer either"
        wins = [w for w in sc.get("windows", []) if w.get("is_on_screen", True) and not w.get("minimized")
                and (w.get("app_name"), None) not in SHELL_WINDOWS and (w.get("app_name"), w.get("title")) not in SHELL_WINDOWS]
        top = max(wins, key=lambda w: w.get("z_index") or -1, default=None)
        if not top:
            return "no window is in front"
        when = "it was already open before this step" if top.get("window_id") in before["ids"] else "it opened with this step"
        return f"{top.get('title')!r} ({top.get('app_name')}) is in front and does not answer; {when}"

    def read_window(self, w):
        """(tree text, words) of another window, with a short deadline; ("", []) when it does not answer."""
        try:
            _, text = self.cua.call("get_window_state", {"pid": w["pid"], "window_id": w["window_id"]},
                                    timeout=READ_DEADLINE)
        except (CallBlocked, RuntimeError) as e:
            logger.warning("window %r did not let itself be read: %s", w.get("title"), e)
            text = ""
        words = tree_words(text)
        if not words and w.get("is_on_screen", True) and w.get("bounds") and self.cua.host:
            # its UI Automation does not answer (a message box over a file dialog, measured): read the screen
            # inside its frame with Windows' own OCR; on macOS the window itself (macos-target D4)
            b = w["bounds"]
            try:
                for line in ocr_lines(self.cua.host, self.cua, w):
                    xy, _, said = line.partition(" ")
                    x, y = (float(v) for v in xy.split(","))
                    if b["x"] <= x < b["x"] + b["width"] and b["y"] <= y < b["y"] + b["height"] and said.strip():
                        words.append(said.strip())
                logger.info("read %r by OCR: %d lines", w.get("title"), len(words))
            except Exception as e:
                logger.warning("OCR of %r failed: %s", w.get("title"), e)
        return text, words

    def after_action(self, what, exp, before, typed=None):
        """Wait for the step's outcome (D1), failing at once on the program's own failure (D2) or on a window
        nobody planned (D4); without `expect:` it looks once."""
        exp = exp or {}
        end = time.time() + float(exp.get("timeout", OUTCOME_WAIT if exp else 0))
        read, opens = {}, exp.get("opens")
        own_text = list(self.failure_ignore or ()) + ([typed] if typed else [])   # typed-text-not-failure D1
        while True:
            sc, _ = self.cua.call("list_windows", {})
            every = sc.get("windows", [])
            wins = [w for w in every if w.get("pid") == before["pid"]] if before["pid"] is not None else []
            for w in wins:
                if w.get("window_id") in before["ids"] or not w.get("title") or w["window_id"] in read:
                    continue
                if w.get("title") == opens and "shows" not in exp:
                    read[w["window_id"]] = ("", [])          # the window it is for; not read: it may not answer
                    continue
                text, words = read[w["window_id"]] = self.read_window(w)
                said = " / ".join(words[:8]) or "(its text is not readable)"
                if failure_word(w["title"] + "\n" + "\n".join(words), self.failure_words, self.failure_ignore):
                    raise ProgramFailure(f"after {what}: {w.get('app_name') or 'the program'} said in {w['title']!r}: {said}")
                buttons = [n[2] for n in map(parse, text.splitlines()) if n and n[1] == "Button" and n[2]]
                if not [b for b in buttons if b.strip().lower() not in TOAST_CLOSE] and text:
                    logger.info("after %s: a toast %r: %s (no choices; not a failure)", what, w["title"], said)
                    continue                     # tolerant-replay D3
                if not (w.get("title") == opens or (self.planned and self.planned(w["title"]))
                        or ("shows" in exp and exp["shows"] in text)):
                    raise OutcomeFailed(f"after {what}: a window nobody planned opened: {w['title']!r} saying {said}"
                                        + (f"; its buttons: {', '.join(buttons[:6])}" if buttons else "")
                                        + " (name it in the step's `expect: {opens: …}` or the tape's `dialogs:`)")
            alive = self.win is not None and any(w.get("window_id") == self.win["window_id"] for w in wins)
            needs_tree = before["lines"] is not None or any(k in exp for k in ("shows", "value", "filled", "enabled"))
            tree = ""
            if needs_tree and exp.get("in"):     # a dialog of the same process: the tape's window stays alive
                w = next((w for w in wins if w.get("title") == exp["in"]), None)
                tree = self.read_window(w)[0] if w else ""
            elif alive and needs_tree:
                try:
                    self.snapshot()
                    tree = self.tree
                except RuntimeError as e:
                    if "No window with window_id" not in str(e):
                        raise
                    alive = False            # it was closing while the window list still showed it (measured)
                    logger.info("%s: the window %r closed", what, self.title)
            if before["lines"] is not None and alive and self.failure_lines:
                had = {l.strip() for l in before["lines"]}     # failure-lines-moved: content, not depth
                for line in shape(tree).splitlines():
                    if line.strip() in had:
                        continue
                    n = parse(line)
                    if n and failure_word(n[2] + " " + (VALUE.search(line).group(1) if VALUE.search(line) else ""),
                                          self.failure_words, own_text):
                        raise ProgramFailure(f"after {what}: {self.title!r} now shows: {line.strip()[:200]}")
            # a named window counts in any process: Electron shows its file picker from another one (measured)
            named = [w for w in every if w.get("title") in (exp.get("opens"), exp.get("closes"))
                     and w.get("pid") != before["pid"]]
            missing = self.outcome_missing(exp, wins + named, tree, read, before.get("file"))
            if not missing:
                if exp:
                    logger.info("%s: outcome reached (%s)", what, ", ".join(k for k in exp if k != "timeout"))
                return
            if time.time() > end:
                raise OutcomeFailed(f"after {what}: " + "; ".join(missing))
            time.sleep(0.4)

    def outcome_missing(self, exp, wins, tree, read, file_before=None):
        """The parts of `expect:` not reached yet, each as a plain sentence (D3)."""
        titles = {w.get("title") for w in wins if w.get("is_on_screen", True) is not False}
        titles |= {n[2] for n in map(parse, tree.splitlines()) if n and n[1] == "Window" and n[0] > 0}
        miss = []
        if "opens" in exp and exp["opens"] not in titles:
            miss.append(f"the window {exp['opens']!r} did not open")
        if "closes" in exp and exp["closes"] in titles:
            miss.append(f"the window {exp['closes']!r} is still open")
        if "shows" in exp and spaces(str(exp["shows"])) not in spaces(tree) \
                and not any(spaces(str(exp["shows"])) in spaces(t) for t, _ in read.values()):
            miss.append(f"{exp['shows']!r} did not appear in the program's windows")
        if "file" in exp:            # file-outcome-and-typing: checked last, it costs a round trip
            now = remote_file_state(self.cua.host, exp["file"]) if not miss else None
            if now is None:
                miss.append(f"the file {exp['file']!r} did not appear")
            elif now == file_before:
                miss.append(f"the file {exp['file']!r} did not change")
        for key in ("value", "filled", "enabled"):
            if key not in exp:
                continue
            sel = exp[key] if isinstance(exp[key], dict) else {"label": exp[key]}
            lines = tree.splitlines()
            if sel.get("field"):         # a caption needs the frames: only the tape window's own fresh tree has them
                e = self.find(sel.get("label"), sel.get("role"), nth=sel.get("nth", 1), id=sel.get("id"),
                              field=sel["field"]) if tree == self.tree else None
                at = next((i for i, l in enumerate(lines) if e and f"[{e['element_index']}] " in l), None)
            else:
                at = next((i for i, l in enumerate(lines) if (n := parse(l)) and (sel.get("label") is None or n[2] == sel["label"])
                           and (sel.get("role") is None or n[1] == sel["role"])
                           and (sel.get("id") is None or re.search(r"\bid=" + re.escape(sel["id"]) + r"[ \]]", l))), None)
            name = sel_name(sel)
            if at is None:
                miss.append(f"{name!r} is not in the window")
                continue
            m = VALUE.search(lines[at])
            value = m.group(1) if m else ""
            if key == "value" and spaces(str(sel.get("contains", ""))) not in spaces(value):
                miss.append(f"{name!r} shows {value!r}, not {sel.get('contains')!r}")
            # 0.34.1 lists a disabled control without actions; 0.47.20 and later index it with `enabled=false`
            if key == "enabled" and ("actions=[" not in lines[at] or "enabled=false" in lines[at]):
                miss.append(f"{name!r} is still disabled")
            if key == "filled":
                depth = parse(lines[at])[0]
                kids = False
                for l in lines[at + 1:]:
                    n = parse(l)
                    if not n:
                        continue
                    if n[0] <= depth:
                        break
                    if n[1] in ITEM_ROLES:   # rows and items; not a combo's arrow, not a grid's empty "Adat panel"
                        kids = True
                        break
                if not (kids or value.strip()):
                    miss.append(f"{name!r} stayed empty")
        return miss

    def _step(self, s):
        kind, arg = next(iter(s.items()))
        if kind in ("click", "type", "key", "hotkey", "set"):
            self.check_dialogs()
            self.dirty = True
        if kind == "focus":
            self.focus(arg)
        elif kind == "click":
            a = arg if isinstance(arg, dict) else {"label": arg}
            e = self.pick(a, float(a.get("timeout", self.wait_default())), enabled_only=True,   # timeout: a slow window
                          reuse=True)
            if not e:
                hint = ("; a number is read as a label: `look --full` indices like [106] belong to one snapshot, "
                        "so give the label and role") if re.fullmatch(r"\d+", str(a.get("label") or "")) else ""
                raise RuntimeError(f"click: {sel_name(a)!r} not found (enabled){hint}{self.nearest_hint(a)}")
            label = e.get("label") or e.get("name") or ""
            d = denied(self.deny, label, e.get("role"), self.title)
            if d:
                logger.warning("refused a click on %s %r in %r: denied by the map entry %s",
                               e.get("role"), label, self.title, d)
                raise DeniedClick(f"click: {e.get('role')} {label!r} in {self.title!r} is denied by the map: {d}")
            e = self.into_view(e, a, f'{e.get("role")} {label!r}')
            args = {**self.win, "element_token": e["element_token"]}
            if a.get("action"):
                args["action"] = a["action"]
            if a.get("foreground"):              # data-driven-import: for controls that drop posted input
                args["delivery_mode"] = "foreground"
            what = f'click on {e.get("role")} "{label}"'
            if self.cursor == "person" and self.mode == "video":
                self.glide_to(e, what)
            before = self.signature(keep=True)      # agent-efficiency D3: read before the action
            try:
                self.cua.call("click", args)
            except CallBlocked as cb:
                # D1: a click that opened a modal window of its process does not return until it closes
                new = sorted(w[1] or "(untitled)" for w in self.process_windows() if w[0] not in {b[0] for b in before[1]})
                if not new:
                    raise
                logger.warning("%s did not return within %.1f s; it opened %s, so it counts as done",
                               what, cb.waited, ", ".join(repr(t) for t in new))
                self.dirty = True
                return
            except RuntimeError as fe:
                # a foreground click that opened a modal: the driver expects its target in front afterwards and
                # reports the program's new dialog as "foreground_unavailable" (measured); that click is done
                m = re.search(r"foreground_unavailable.*?actual foreground HWND (0x[0-9a-fA-F]+)", str(fe), re.S)
                if not m:
                    raise
                fg, end = int(m.group(1), 16), time.time() + 3.0
                while True:                      # the new dialog reaches the window list a moment later
                    now = {w[0] for w in self.process_windows()}
                    new = now - {b[0] for b in before[1]}
                    # done: the foreground is a new window of the program, or the clicked window closed (a
                    # confirm whose answer opened a progress window that is already gone, measured)
                    done = fg in new or self.win["window_id"] not in now
                    opens = (a.get("expect") or {}).get("opens")
                    if not done and opens:   # a named dialog of another process (Electron's file picker, measured)
                        done = any(w.get("window_id") == fg and w.get("title") == opens
                                   for w in self.cua.call("list_windows", {})[0].get("windows", []))
                    if done or time.time() > end:
                        break
                    time.sleep(0.3)
                if not done:
                    logger.warning("%s: foreground went to %s, not to a new window of the program (new: %s)",
                                   what, m.group(1), sorted(new))
                    raise
                logger.warning("%s: the driver reports the foreground moved; it moved to a new window of the program "
                               "(%s), so the click counts as done", what, m.group(1))
                self.dirty = True
                return
            self.dirty = True
            if a.get("effect") == "none" or e.get("selected") or a.get("expect") or self.quiet:
                # D2: an already selected tab or radio button rightly changes nothing when clicked again
                logger.debug("%s: no effect check (%s)", what, "effect: none" if a.get("effect") == "none" else "already selected")
            else:
                dialog = self.in_dialog(e) if label in CLOSE_LABELS else None
                self.check_effect(before, what, close=dialog)
        elif kind == "expect" and isinstance(arg, dict) and "file" in arg:
            end = time.time() + float(arg.get("timeout", 8.0))   # file-outcome-and-typing: another program's file
            while (state := remote_file_state(self.cua.host, arg["file"])) is None and time.time() < end:
                if getattr(self, "answers", None) and not self.answering and self.win is not None:
                    self.snapshot()                  # prompt-answers: a prompt may come while the file is made
                    self.answer_prompts()
                time.sleep(2.0)
            if state is None:
                raise OutcomeFailed(f"the file {arg['file']!r} did not appear within {float(arg.get('timeout', 8.0)):g} s")
            logger.info("file found on the target: %s (%d bytes)", arg["file"], state[0])
        elif kind == "expect" and isinstance(arg, dict) and "text" in arg:
            end = time.time() + arg.get("timeout", 8.0)      # data-driven-import: a message the program shows
            while True:
                self.snapshot()
                self.answer_prompts()
                if spaces(str(arg["text"])) in spaces(self.tree) or time.time() > end:
                    break
                time.sleep(0.4)
            if spaces(str(arg["text"])) not in spaces(self.tree):
                raise AssertionError(f"expected text {arg['text']!r} did not appear in {self.title!r}")
            logger.info("text found in %r: %s", self.title, arg["text"])
        elif kind == "expect":
            a = arg if isinstance(arg, dict) else {"label": arg}
            if not self.pick(a, a.get("timeout", self.wait_default())):
                raise AssertionError(f"expected {a.get('role') or 'element'} {sel_name(a)!r} did not appear")
        elif kind == "absent":
            a = arg if isinstance(arg, dict) else {"label": arg}
            if not self.wait_gone(a.get("label"), a.get("role"), a.get("timeout", self.wait_default()), a.get("prefix", False),
                                  a.get("nth", 1), a.get("id"), a.get("field")):
                raise AssertionError(f"{a.get('role') or 'element'} {sel_name(a)!r} did not go away")
        elif kind == "type":
            a = arg if isinstance(arg, dict) else {"text": arg}
            if "env" in a or "file" in a:
                a = {**a, "text": secret_text(a)}    # read now, on the controller; the step keeps only the name
            if a.get("into") and self.mac and a.get("os"):   # mac-file-dialog D1: a keyboard's events
                if isinstance(a.get("at"), dict):
                    self.mac_at_click(a)         # real-click-policy D1: a real click into the field first
                else:
                    self.check_front(a["into"])
                mac_input(self.cua.host, "type", "-", stdin=a["text"], audit=self.cua.audit, secret=a.get("secret", False))
                self.dirty = True
                return
            if a.get("into") and self.mac:       # macos-target D5: raised, verified in front, the driver types
                ids = self.check_front(a["into"])
                self.cua.call("type_text", {**ids, "text": a["text"], "delivery_mode": "foreground"},
                              secret=a.get("secret", False))
                self.dirty = True
                return
            if a.get("into") and a.get("os"):    # the driver cannot type there at all: Windows' own input
                self.os_send(a, sendkeys_text(a["text"]), a.get("secret", False))
                self.dirty = True
                return
            if a.get("into"):                    # a dialog whose UI Automation does not answer: type to the front
                self.check_front(a["into"])
                self.cua.call("type_text", {"text": a["text"], "scope": "desktop", "delivery_mode": "foreground"},
                              secret=a.get("secret", False))
                self.dirty = True
                return
            mode = a.get("typing", self.typing)
            if mode not in ("fast", "human", "paste"):
                raise ValueError(f"type: typing must be fast, human or paste, not {mode!r}")
            if mode == "paste" and a.get("secret"):
                raise ValueError("type: a secret is never pasted (it would stay on the clipboard); use typing: fast")
            check = a.get("effect") != "none" and not a.get("secret") and not a.get("expect") and a["text"].strip() \
                and not self.quiet                   # form-replay D1
            if check:
                self.snapshot()
                before = self.signature(keep=True)      # agent-efficiency D3: read before the action
            if mode == "paste":
                os_clipboard(self.cua.host, a["text"], self.cua.audit)
                self.cua.call("hotkey", {**self.win, "keys": ["cmd" if self.mac else "ctrl", "v"],
                                         "delivery_mode": "foreground"})
            elif mode == "human" and self.mode == "video":
                self.type_like_a_person(a["text"], float(a.get("typing_cps", self.typing_cps)), a.get("secret", False))
            else:
                self.type_text(a["text"], a.get("chunk"), a.get("secret", False))
            if check:   # D3: the text must show, or the window at least change; a secret is never read back
                what = f"type {a['text'][:30]!r}"
                try:
                    self.check_effect(before, what, text=a["text"])
                except TypedOther as e:     # type-verify-whole: once more, in chunks, over the field's content
                    logger.warning("%s: the field reads %r; typing it again in chunks of %d", what, e.read,
                                   int(a.get("chunk") or TYPE_CHUNK))
                    self.cua.call("hotkey", {**self.win, "keys": ["cmd" if self.mac else "ctrl", "a"],
                                             "delivery_mode": "foreground"})
                    self.type_text(a["text"], a.get("chunk") or TYPE_CHUNK)
                    try:
                        self.check_effect(before, what, text=a["text"])
                    except TypedOther as e2:
                        raise AssertionError(f"{what}: typed {a['text']!r}, the field reads {e2.read!r} "
                                             "(typed twice, the second time in chunks)") from None
        elif kind == "hotkey":
            self.cua.call("hotkey", {**self.win, "keys": list(arg), "delivery_mode": "foreground"})
        elif kind == "key":
            a = arg if isinstance(arg, dict) else {"key": arg}
            if a.get("into") and self.mac and a.get("os"):   # mac-file-dialog D1
                if isinstance(a.get("at"), dict):
                    self.mac_at_click(a)         # real-click-policy D1: `key: ""` is a click alone
                else:
                    self.check_front(a["into"])
                if a["key"]:
                    mac_input(self.cua.host, "key", a["key"], audit=self.cua.audit)
            elif a.get("into") and self.mac:     # macos-target D5
                ids = self.check_front(a["into"])
                self.cua.call("press_key", {**ids, "key": a["key"], "delivery_mode": "foreground"})
            elif a.get("into") and a.get("os"):
                self.os_send(a, SENDKEYS_NAMES.get(a["key"].lower(), a["key"]))
            elif a.get("into"):
                self.check_front(a["into"])
                self.cua.call("press_key", {"key": a["key"], "scope": "desktop", "delivery_mode": "foreground"})
            else:
                self.cua.call("press_key", {**self.win, "key": a["key"], "delivery_mode": "foreground"})
        elif kind == "set":
            # a control's value through UI Automation (data-driven-import D1): a DevExpress combo whose items only
            # exist while its drop-down is open, and the drop-down ignores background clicks (measured)
            if "env" in arg or "file" in arg:    # secret-set: read now, on the controller; the step keeps the name
                value = secret_text(arg, "set")
            elif "value" in arg:
                value = str(arg["value"])
            else:
                raise ValueError("set: needs `value`, or `env`/`file` with `secret: true`")
            e = self.pick(arg, enabled_only=True, reuse=True)
            if not e:
                raise RuntimeError(f"set: {sel_name(arg)!r} not found (enabled){self.nearest_hint(arg)}")
            self.cua.call("set_value", {**self.win, "element_token": e["element_token"], "value": value},
                          secret=arg.get("secret", False))
        elif kind == "open_file" and self.mac:
            self.mac_open_file(arg)
        elif kind == "open_file":
            # the standard Windows file dialog through its own controls (data-driven-import): no UI Automation,
            # no keyboard focus, no locale-dependent accelerator
            dialog = arg.get("dialog", "Megnyitás")
            out = os_input(self.cua.host, dialog, "", self.cua.audit, file=arg["path"])
            self.dirty = True
            if out.get("box"):               # the program answered with a message box: its own words (outcome D2)
                sc, _ = self.cua.call("list_windows", {})
                w = next((w for w in sc.get("windows", []) if w.get("window_id") == out["box"]), None)
                words = self.read_window(w)[1] if w else []
                said = " / ".join(x for x in words if x != dialog)[:300] or out.get("message") or "(its text is not readable)"
                raise ProgramFailure(f"opening {arg['path']!r} in {dialog!r}: "
                                     f"{(w or {}).get('app_name') or 'the program'} answered in {dialog!r}: {said}")
            if not out.get("closed"):
                raise OutcomeFailed(f"opening {arg['path']!r}: the file dialog {dialog!r} is still open after OK; "
                                    "the file was not opened")
        elif kind == "check_table":
            self.check_table(arg)
        elif kind == "check_value":
            self.check_value(arg)
        elif kind == "tidy":
            self.tidy(arg)
        elif kind == "caption":
            if self.t_rec is not None:
                self.captions.append((time.time() - self.t_rec, arg))
        elif kind == "redact":
            if self.mode == "video":
                self.redactions.append((time.time() - self.t_rec if self.t_rec is not None else 0.0, arg))
        elif kind == "pause":
            if self.mode == "video":
                time.sleep(float(arg))
        else:
            raise ValueError(f"unknown step {kind!r}")


def hide_secret(step):
    """A step with `secret: true`, its typed or set value redacted: a `${var}` is substituted by then."""
    if not isinstance(step, dict) or len(step) != 1:
        return step
    kind, arg = next(iter(step.items()))
    if isinstance(arg, dict) and arg.get("secret"):
        return {kind: {k: ("<redacted>" if k in ("text", "value") else v) for k, v in arg.items()}}
    return step


def repair_bundle(path, tape_name, index, written, resolved, map_entry, error, tree_text, ignore=None):
    """What the agent needs to fix a failed step (design D1), and nothing it does not: the elements,
    any open dialog and the texts, without the map's ignore regions."""
    written, resolved = hide_secret(written), hide_secret(resolved)
    kept, hidden = apply_ignore(tree_text.splitlines(), ignore)
    lines = compact(kept, texts=True)
    note = f", {hidden} hidden by the map's ignore regions" if hidden else ""
    body = [f"# Repair: {tape_name}, step {index}", "",
            f"- error: {error}",
            f"- step as written: `{json.dumps(written, ensure_ascii=False)}`",
            f"- step resolved: `{json.dumps(resolved, ensure_ascii=False)}`",
            f"- map entry: `{map_entry}`" if map_entry else "- map entry: none (inline selector)", "",
            f"## The window now: {len(lines)} elements, dialogs and texts{note}", "",
            *[f"- {l}" for l in lines], "",
            "Fix the map entry when the step used one, otherwise the tape. More: `desktape.py look --ocr`."]
    open(path, "w", encoding="utf-8").write("\n".join(body) + "\n")
    return path


# record-liveness: ffmpeg is a required piece of a Windows target (the driver records video through it, desktape burns
# captions with it). Found in winget's package folder in any version (9.0.1 and 9.0.2 measured, the newest wins), then on
# the PATH, then by winget's link last: the link does not run from an SSH logon ("cannot find the path", measured).
FFMPEG_WIN_LINK = r"%LOCALAPPDATA%\Microsoft\WinGet\Links\ffmpeg.exe"
FFMPEG_WIN_PKGS = r"%LOCALAPPDATA%\Microsoft\WinGet\Packages"
FFMPEG_WIN_PROBE = (f'(for /d %D in ("{FFMPEG_WIN_PKGS}\\Gyan.FFmpeg*") do @for /d %E in ("%D\\ffmpeg-*") do '
                    f'@if exist "%E\\bin\\ffmpeg.exe" echo %E\\bin\\ffmpeg.exe) & (where ffmpeg 2>nul) & '
                    f'(if exist "{FFMPEG_WIN_LINK}" echo {FFMPEG_WIN_LINK})')
FFMPEGS = {}            # host -> ffmpeg's path on it, or None


def find_ffmpeg_win(exists=os.path.exists, which=shutil.which, glob_=glob.glob):
    """ffmpeg on this Windows machine: the newest in winget's package folder, the PATH, then winget's link."""
    hits = sorted(glob_(os.path.join(os.path.expandvars(FFMPEG_WIN_PKGS), "Gyan.FFmpeg*", "ffmpeg-*", "bin", "ffmpeg.exe")))
    if hits:
        return hits[-1]
    if which("ffmpeg"):
        return which("ffmpeg")
    link = os.path.expandvars(FFMPEG_WIN_LINK)
    return link if exists(link) else None


def need_ffmpeg(t, what):
    """A video run or `record` does not start on a target without ffmpeg: the install command instead."""
    if not t.ffmpeg():
        how = INSTALL["ffmpeg"]["darwin" if t.mac else "linux" if t.linux else "win32"]
        raise RuntimeError(f"{what}: ffmpeg is missing on {t.host}; install it there with `{how}` "
                           "(`desktape doctor` checks it)")


def srt(captions, total):
    def ts(t):
        ms = int(round(t * 1000)); return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"
    return "\n".join(f"{i + 1}\n{ts(t)} --> {ts(end)}\n{txt}\n"
                     for i, (t, end, txt) in enumerate(caption_spans(captions, total)))


def caption_spans(captions, total):
    """(start, end, text) per caption; an empty caption only ends the one before it."""
    return [(t, captions[i + 1][0] if i + 1 < len(captions) else total, txt)
            for i, (t, txt) in enumerate(captions) if txt]


FFMPEG_MAC = "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg"   # keg-only; the plain formula has no drawtext (measured)
FONT = {"windows": "C\\:/Windows/Fonts/segoeui.ttf", "macos": "/System/Library/Fonts/SFNS.ttf",
        "linux": "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"}


def video_filters(captions, spans, total, font=FONT["windows"]):
    """The ffmpeg filter chain: redaction boxes first, so a caption stays readable over one."""
    def when(t0, t1):
        if t1 is None:
            return "" if t0 == 0 else f":enable='gte(t\\,{t0:.2f})'"
        return f":enable='between(t\\,{t0:.2f}\\,{t1:.2f})'"
    parts = [f"drawbox=x={b['x']}:y={b['y']}:w={b['w']}:h={b['h']}:color=0x9a9a9a:t=fill{when(t0, t1)}"
             for t0, t1, b in spans]
    for t, end, txt in caption_spans(captions, total):
        safe = txt.replace("\\", "\\\\").replace(":", "\\:").replace("'", "’").replace(",", "\\,")
        parts.append(f"drawtext=fontfile='{font}':text='{safe}':"
                     f"enable='between(t\\,{t:.2f}\\,{end:.2f})':x=(w-text_w)/2:y=h-110:"
                     f"fontsize=40:fontcolor=white:box=1:boxcolor=black@0.6:boxborderw=16")
    return ",\n".join(parts) or "null"


def burn_captions_remote(host, rec_rel, captions, spans, total, local_dir, name):
    """Burn boxes and captions with the Windows host's ffmpeg (full build has drawtext; the local one may
    not). The filter goes in a script file, so no caption text passes through cmd quoting."""
    t = Target(host)
    flt = os.path.join(local_dir, "captions.ffscript")
    open(flt, "w", encoding="utf-8").write(video_filters(captions, spans, total, FONT[t.os]))
    open(os.path.join(local_dir, f"{name}.srt"), "w", encoding="utf-8").write(srt(captions, total))
    t.put(flt, f"{rec_rel}/captions.ffscript")
    if t.posix:                               # macos-target D7: Homebrew's ffmpeg-full on the Mac; Linux: its own
        r = t.sh(f'cd "$HOME/{rec_rel}" && {FFMPEG_MAC if t.mac else t.ffmpeg()} -y -loglevel error -i recording.mp4 '
                 f'-/filter:v captions.ffscript -c:v libx264 -crf 20 -preset veryfast captioned.mp4')
        if r.returncode:
            raise RuntimeError(f"ffmpeg on the Mac failed ({r.stderr.strip()[-200:] or r.returncode}); "
                               "it needs `brew install ffmpeg-full` (docs/macos-setup.md step 6)")
    else:
        win = rec_rel.replace("/", "\\")
        need_ffmpeg(t, "burning the captions")
        t.sh(f'cd /d "%USERPROFILE%\\{win}" && "{t.cmd_path(t.ffmpeg())}" -y -loglevel error -i recording.mp4 '
             f'-/filter:v captions.ffscript -c:v libx264 -crf 20 -preset veryfast captioned.mp4', check=True)
    out = os.path.join(local_dir, f"{name}.mp4")
    t.get(f"{rec_rel}/captioned.mp4", out)
    return out


def new_run_dir(name, mode):
    d = os.path.join(RUNS, f"{time.strftime('%Y%m%d-%H%M%S')}-{name}-{mode}")
    os.makedirs(d, exist_ok=True)
    return d


def cmd_run(a):
    tape = yaml.safe_load(open(a.tape, encoding="utf-8"))
    amap = load_map(tape.get("map"))
    values, uploads = parse_vars(a.var)
    values = tape_values(tape.get("vars"), values, uploads)
    tape["steps"] = expand_each(tape["steps"], values)   # row-loop: one block per data row, before anything else
    # a misspelt @name or a missing variable stops here; substituted after resolving, so a map's `expect:`
    # default can use a variable (step-outcome-check D1)
    plan = [(substitute(s, values), e) for s, e in resolve_all(tape["steps"], amap)]
    deny = deny_entries(amap)
    check_tape_deny(plan, deny)                      # … and so does a click the map denies
    check_selectors(plan)                            # … and a selector that names nothing
    check_form_replay(tape, plan)                    # … and a wrong settle / click_wait / anchored at (form-replay)
    answers = tape_answers(tape, amap, values)       # prompt-answers: checked like the steps, before any tool call
    answers = with_map_answers(answers, amap, values, tape.get("map"))   # map-answers: the app's own, after the tape's
    check_tape_deny([st for h in answers for st in h["plan"]], deny)
    tape["_answers"] = answers
    tape_boxes = boxes(tape.get("redact", []), "tape redact")
    redacting = bool(tape_boxes) or any("redact" in s and s["redact"] for s, _ in plan)
    with box_lock(a.host, f"run {a.tape}", exclusive=getattr(a, "exclusive", False), queue=queue_wanted(a)) as lk:    # box-lock: after the offline checks, so a broken tape never waits
        if uploads:                                  # data-driven-import: now the real target paths
            values = upload_vars(a.host, uploads, values)
            plan = [(substitute(s, values), e) for s, e in resolve_all(tape["steps"], amap)]
        return run_tape(a, tape, amap, plan, deny, tape_boxes, redacting, lk)


REPAIR_MODEL = "claude-haiku-5-5"     # tolerant-replay: the owner asked for a small model
REPAIR_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["found", "label", "role", "prefix", "reason"],
                 "properties": {"found": {"type": "boolean"}, "label": {"type": "string"}, "role": {"type": "string"},
                                "prefix": {"type": "boolean"}, "reason": {"type": "string"}}}
REPAIR_SYSTEM = ("You repair one step of a desktop UI automation tape. The step's selector no longer matches any element "
                 "in the window. From the step and the window's element list, name the one element the step meant: its "
                 "exact label and role as listed, and prefix=true only if the label must match by its start (a changing "
                 "suffix such as a count). If no element plausibly fits, set found=false. Never pick a different action "
                 "than the step's (a Delete for a Save, a Log out for a Close).")


def repair_prompt(step, title, tree):
    """tolerant-replay D5: the step and the element tree, with typed values stripped (a field may hold a secret)."""
    shown = re.sub(r"\bvalue=(\"[^\"]*\"|\S+)", "value=…", tree or "")
    return (f"Window: {title}\nThe step (YAML): {json.dumps(hide_secret(step), ensure_ascii=False)}\n"
            f"Its error: the selector matched nothing.\nElements:\n{shown[:60000]}")


def ask_repair_model(prompt, model):
    """One call; returns the parsed JSON proposal. Imported here so desktape needs the SDK only with --repair model."""
    try:
        import anthropic
    except ImportError:
        raise RuntimeError("--repair model needs the Anthropic SDK: pip install anthropic (or uv run --with anthropic)")
    client = anthropic.Anthropic()
    r = client.messages.create(model=model, max_tokens=2000, system=REPAIR_SYSTEM,
                               messages=[{"role": "user", "content": prompt}],
                               output_config={"format": {"type": "json_schema", "schema": REPAIR_SCHEMA}})
    if r.stop_reason == "refusal":
        raise RuntimeError("the repair model declined")
    return json.loads(next(b.text for b in r.content if b.type == "text"))


SELECTOR_KEYS = ("label", "role", "prefix", "id", "field", "nth")


def repaired_step(step, proposal):
    """The step with its selector replaced by the proposal's, keeping every other key (expect, foreground…)."""
    kind, arg = next(iter(step.items()))
    a = dict(arg) if isinstance(arg, dict) else {"label": arg}
    for k in SELECTOR_KEYS:
        a.pop(k, None)
    a.update({"label": proposal["label"], "role": proposal["role"]})
    if proposal.get("prefix"):
        a["prefix"] = True
    return {kind: a}


def try_repair(r, step, entry, err, model, log):
    """tolerant-replay D1: ask once, validate like a hand-written step, run it. Returns the new step or None."""
    kind, arg = next(iter(step.items()))
    if kind not in ("click", "expect", "set", "focus") or "not found" not in str(err) and "did not appear" not in str(err):
        return None
    if r.win is None:
        return None
    r.snapshot()
    prompt = repair_prompt(step, r.title, r.tree)
    proposal = (getattr(r, "repair_fn", None) or (lambda p: ask_repair_model(p, model)))(prompt)
    r.model_calls = getattr(r, "model_calls", 0) + 1
    log({"tool": "repair_model", "model": model, "step": hide_secret(step), "proposal": proposal})
    if not proposal.get("found"):
        logger.warning("repair: the model found no element for %s: %s", describe_step(kind, arg), proposal.get("reason"))
        return None
    new = repaired_step(step, proposal)
    hits = select(r.elements, r.tree, proposal["label"], proposal["role"] or None, bool(proposal.get("prefix")))
    if len(hits) != 1:
        logger.warning("repair: the proposal %r matches %d elements, not one; not used", proposal["label"], len(hits))
        return None
    check_selectors([(new, entry)])
    logger.info("repair: %s -> %s (%s)", json.dumps(arg, ensure_ascii=False)[:80], proposal["label"], proposal["reason"][:80])
    r.step(new)                      # the same effect and outcome checks as any step
    return new


def cua_audit(run_dir, rec):
    """A model call goes into the run's audit.jsonl like a driver call (secrets already hidden)."""
    with open(os.path.join(run_dir, "audit.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps({"t": round(time.time(), 3), **rec}, ensure_ascii=False) + "\n")


def write_back(tape, amap_name, entry, i, old, new, run_dir):
    """A map entry is fixed in the map file (the old value kept as a comment); an inline step goes to repaired.yaml."""
    kind, arg = next(iter(new.items()))
    sel = {k: arg[k] for k in SELECTOR_KEYS if k in arg}
    if entry and amap_name:
        path = amap_name if os.path.exists(amap_name) else os.path.join(HERE, "maps", f"{amap_name}.yaml")
        lines = open(path, encoding="utf-8").read().splitlines(keepends=True)
        at = next((j for j, l in enumerate(lines) if re.match(rf"\s+{re.escape(entry)}:\s", l)), None)
        if at is not None:
            ind = re.match(r"\s*", lines[at]).group(0)
            was = lines[at].strip()
            lines[at] = (f"{ind}{entry}: {json.dumps(sel, ensure_ascii=False)}   "
                         f"# repaired {time.strftime('%Y-%m-%d')} by --repair model; was: {was[len(entry) + 1:].strip()[:80]}\n")
            open(path, "w", encoding="utf-8").writelines(lines)
            logger.info("repair: map %s entry %s updated", path, entry)
            return path
    out = os.path.join(run_dir, "repaired.yaml")
    with open(out, "a", encoding="utf-8") as f:
        yaml.safe_dump([{"tape": tape["name"], "step": i, "was": old, "now": new}], f, allow_unicode=True, sort_keys=False)
    logger.info("repair: inline step %d written to %s (apply it to the tape)", i, out)
    return out


def last_dialog_check(r):
    """The unplanned-dialog check after the last step. When that step closed the tape's own window (a „Run” that
    starts an installer, measured), there is no window left to read: the check is skipped, not the run crashed."""
    try:
        r.check_dialogs()
    except RuntimeError as e:
        if "No window with window_id" not in str(e):
            raise
        logger.info("after the last step: %r closed with it; no dialog check", r.title)


def run_tape(a, tape, amap, plan, deny, tape_boxes, redacting, lk=None):
    run_dir = new_run_dir(tape["name"], a.mode)
    stamp = os.path.basename(run_dir).split("-")[0] + "-" + os.path.basename(run_dir).split("-")[1]
    cua = Cua(a.host, os.path.join(run_dir, "audit.jsonl"))
    if lk:
        cua.on_blocked = lambda tool, args, waited: lk.status(state="blocked", error=f"{tool} did not answer "
                                                              f"within {waited:.1f} s")
    r = Runner(cua, a.mode)
    r.deny, r.expected = deny, expected_dialogs(tape, amap, plan)
    r.answers = [{"name": h["name"], "when": h["when"], "steps": [st for st, _ in h["plan"]], "once": h["once"],
                  "fired": False, "seen": False} for h in tape.get("_answers", [])]
    r.planned = r.expected                            # step-outcome-check D4: the same names, right after a step
    r.typing, r.typing_cps = tape.get("typing", "fast"), float(tape.get("typing_cps", 12))
    r.patience = float(tape.get("patience", 30))      # tolerant-replay D2: settle-wait and default element waits
    r.quiet = settle_off(tape)                           # form-replay D1
    r.click_wait = tape.get("click_wait")               # form-replay D3
    r.cursor, r.glide_ms = tape.get("cursor", "agent"), int(tape.get("cursor_glide_ms", 500))
    bad = (f"tape: cursor is agent or person, not {r.cursor!r}" if r.cursor not in ("agent", "person") else
           "tape: cursor: person is for macOS targets; on Windows the agent cursor is desktape's signature in the "
           "video (person-cursor D3)" if r.cursor == "person" and not getattr(cua, "mac", False) else None)
    if bad:
        cua.close()
        raise ValueError(bad)
    if r.cursor == "person" and a.mode == "video":
        cua.hide_agent_cursor()
    r.failure_words += (amap or {}).get("failure_words") or []
    r.failure_ignore = (amap or {}).get("failure_ignore") or []
    r.failure_lines = (amap or {}).get("failure_lines", True) is not False
    rec_dir = rec_rel = None
    if a.mode == "video":
        # The daemon has no HOME on Windows, so the recording directory must be absolute (macOS: the same rule).
        tt = Target(a.host)
        try:
            need_ffmpeg(tt, "video mode")
        except RuntimeError:
            cua.close()
            raise
        profile = tt.home()
        rec_rel = f"desktape/rec/{stamp}"
        rec_dir = profile + "/" + rec_rel if tt.posix else profile + "\\" + rec_rel.replace("/", "\\")
    t0 = time.time(); failed = None; done = 0; repair = None; frame_set = False; repairs = []
    seg = None; deaths = []; on_dead = tape.get("on_dead", "fail")
    if on_dead not in ("fail", "alert"):
        raise ValueError(f"tape: on_dead is fail or alert, not {on_dead!r}")
    logger.info("tape %s, mode %s, %d steps, run dir %s", tape["name"], a.mode, len(plan), run_dir)
    try:
        for i, (s, entry) in enumerate(plan):
            if a.mode == "video" and r.t_rec is None and r.win is not None:
                seg = Segments(cua, tt, rec_dir, on_dead=lambda text: alert(
                    f"desktape {a.host}: run {tape['name']}: {text}; recording goes on in a new segment"))
                try:
                    seg.start()                  # stopped in the finally below
                except Exception as e:           # no recording, no video run: but a summary and last.json
                    seg = None
                    failed = f"step {i}: the screen recording did not start: {e}"
                    logger.error("tape failed at %s", failed)
                    break
                r.t_rec = seg.t0
            if seg:                              # record-segments: a dead or full segment is followed by the next
                try:
                    dead = seg.tick()
                except RuntimeError as e:        # record-fail-loud: the connection closed and none could be opened
                    failed = f"step {i}: the screen recording: {e}"
                    logger.error("tape failed at %s", failed)
                    alert(f"desktape {a.host}: run {tape['name']} stopped at {failed}")
                    break
                if dead:
                    deaths.append(f"step {i}: {dead}")
            desc = f"{tape['name']} step {i}: " + json.dumps(tape["steps"][i], ensure_ascii=False)[:100]
            if lk:
                lk.status(state="running", step=desc)
            try:
                try:
                    r.step(s)
                except Exception as e0:
                    new = try_repair(r, s, entry, e0, getattr(a, "repair_model", REPAIR_MODEL),
                                     lambda rec: cua_audit(run_dir, rec)) if getattr(a, "repair", "none") == "model" else None
                    if new is None:
                        raise
                    repairs.append({"step": i, "was": tape["steps"][i], "now": new,
                                    "written": write_back(tape, tape.get("map"), entry, i, tape["steps"][i], new, run_dir)})
                if "focus" in s and tape.get("window") and not frame_set:
                    r.set_frame(tape["window"]); frame_set = True
            except Exception as e:
                failed = f"step {i}: {e}"
                logger.error("tape failed at %s", failed)
                if r.win is not None:
                    try:
                        r.snapshot()
                    except Exception as e2:
                        logger.warning("no snapshot for the repair bundle: %s", e2)
                repair = repair_bundle(os.path.join(run_dir, "repair.md"), tape["name"], i, tape["steps"][i],
                                       s, entry, e, r.tree, ignores(amap, a.host))
                st = strike(lk, a.host, desc, e, run_dir, r.tree, ignores(amap, a.host)) if lk else {}
                if st.get("state") not in ("stuck", "blocked"):    # step-outcome-check D5: they alerted already
                    alert(f"desktape {a.host}: run {tape['name']} stopped at {failed}")
                break
            if lk:
                lk.status(last_ok_at=time.time())
            done += 1
            logger.info("step %d ok: %s", i, json.dumps(tape["steps"][i], ensure_ascii=False)[:100])
            if a.mode == "video" and not {"pause", "redact"} & s.keys():
                time.sleep(tape.get("video_pause", 1.2))
        if seg:
            seg.tick()
        if failed is None and r.win is not None:
            time.sleep(DIALOG_SETTLE)            # replay-guards D4: a dialog the last step opens takes a moment
            r.dirty = True
            try:
                last_dialog_check(r)
            except AssertionError as e:
                failed = f"after the last step: {e}"
                logger.error("tape failed %s", failed)
                repair = repair_bundle(os.path.join(run_dir, "repair.md"), tape["name"], len(plan),
                                       {"after": "the last step"}, {"after": "the last step"}, None, e, r.tree,
                                       ignores(amap, a.host))
    finally:
        total = time.time() - (r.t_rec or t0)
        if seg:
            time.sleep(1.0)
            seg.stop()
        cua.close()
    if failed is None and deaths and on_dead != "alert":   # the take has a hole: not a good take
        failed = f"the recording has {len(deaths)} gap(s): " + "; ".join(deaths)
    if lk and failed is None:
        passed(lk, f"{tape['name']}: all {len(plan)} steps")
    summary = {"tape": tape["name"], "mode": a.mode, "map": tape.get("map"), "steps": len(plan), "passed": done,
               "failed": failed, "seconds": round(time.time() - t0, 1), "snapshots": r.snapshots,
               "model_calls": getattr(r, "model_calls", 0)}
    if r.checks:
        summary["checks"] = r.checks
    if r.answered:
        summary["answered"] = r.answered
    if repairs:
        summary["repaired"] = repairs
    if repair:
        summary["repair"] = repair
    if r.t_rec is not None:
        summary["recording_started_at"] = utc_iso(r.t_rec)   # screen-record: lines this video up with another
        if seg:
            summary["recording"] = seg.summary(total)
    if r.t_rec is not None:
        local_raw = os.path.join(run_dir, "recording.mp4")
        try:
            caps, reds, length = r.captions, r.redactions, total
            if seg:         # record-segments: the parts joined on the target; the gaps are not in the video
                seg.join()
                vt = seg.video_time
                caps = [(vt(c), x) for c, x in r.captions]
                reds = [(vt(c), x) for c, x in r.redactions]
                length = vt(total)
                summary["recording"] = seg.summary(total)    # now with each part's bytes
            if redacting:   # video-redaction D3: the raw file is what the tape hides, so it stays out
                logger.info("tape redacts: the unredacted recording is not downloaded")
            else:
                Target(a.host).get(f"{rec_rel}/recording.mp4", local_raw)
            spans = redact_spans(tape_boxes, reds)
            summary["video"] = burn_captions_remote(a.host, rec_rel, caps, spans, length, run_dir,
                                                    tape["name"])
            if seg and not redacting:   # record-fail-loud: a segment ffmpeg cannot read comes too (a repair tool may save it)
                files, _ = seg.keep(rec_rel, run_dir, [p for p in seg.parts if p.get("unreadable")])
                if files:
                    summary["segment_files"] = files
            # The recordings show the whole screen: once both are here, none stays on the target.
            if Target(a.host).mac:
                Target(a.host).sh(f'rm -rf "$HOME/{rec_rel}"')        # rec_rel is desktape/rec/<stamp>, never empty
            else:
                Target(a.host).sh(f'rmdir /s /q "%USERPROFILE%\\{rec_rel.replace(chr(47), chr(92))}"')
            logger.info("removed the target's copy of the recording: %s", rec_rel)
        except Exception as e:
            logger.warning("video post-processing failed, the recording stays on the target in %s: %s", rec_rel, e)
            summary["video"] = f"failed: {e}"
    json.dump(summary, open(os.path.join(run_dir, "summary.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    # file-outcome-and-typing: the newest run's summary at a fixed path, so another tape (or a person) can wait
    # for "a run finished" with expect: {file: <runs>/last.json}
    json.dump({**summary, "run_dir": run_dir}, open(os.path.join(RUNS, "last.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 1 if failed else 0


def window_fits(want, title):
    """focus-window-id: does a window's title fit a focus selector's title (exact, prefix or suffix)?"""
    t = want.get("title") if isinstance(want, dict) else want
    if t is None:
        return True
    if isinstance(want, dict) and want.get("prefix"):
        return title.startswith(t)
    if isinstance(want, dict) and want.get("suffix"):
        return title.endswith(t)
    return title == t


def same_title_ids(wins):
    return ", ".join(f"window {x.get('window_id')} pid {x.get('pid')}" for x in wins)


def window_arg(v):
    """focus-window-id: `--window` is a title, or a YAML flow mapping with the keys `focus` takes."""
    if isinstance(v, str) and v.lstrip().startswith("{"):
        d = yaml.safe_load(v)
        if not isinstance(d, dict) or not ({"title", "window_id"} & set(d)):
            raise SystemExit(f"--window: a mapping needs `title` or `window_id`, got {v!r}")
        return d
    return v


def window_name(want):
    """A window selector as one string: for messages and for look's state file."""
    if not isinstance(want, dict):
        return str(want)
    return str(want.get("title") or "") + (f" #{want['window_id']}" if want.get("window_id") is not None else "")


def window_title(a):
    if a.window:
        return a.window
    amap = load_map(a.map)
    return amap["window"] if amap else "Claude"


def look_lines(tree_text, ignore, full=False, texts=False, new=False, grep=None, state=None):
    """What `look` prints: ignore regions, then elements / dialogs / texts, then `--new`, then `--grep`
    (design D1 of look-refinements). The compact lines are saved to `state` for the next `--new`.
    Returns (lines, labelled lines hidden by ignore, unchanged lines left out or None)."""
    kept, hidden = apply_ignore(tree_text.splitlines(), ignore)
    lines = kept if full else compact(kept, texts=texts)
    unchanged = None
    if state and not full:
        before = set(open(state, encoding="utf-8").read().splitlines()) if os.path.exists(state) else set()
        os.makedirs(os.path.dirname(state), exist_ok=True)
        open(state, "w", encoding="utf-8").write("\n".join(lines) + "\n")
        if new:
            unchanged = sum(1 for l in lines if l in before)
            lines = [l for l in lines if l not in before]
    if grep:
        rx = re.compile(grep, re.IGNORECASE)
        lines = [l for l in lines if rx.search(l)]
    return fold_repeats(lines), hidden, unchanged


def fold_repeats(lines):
    """lean-look D1: a line printed several times costs the reading agent tokens each time; print it once, where the
    first one was, with its count."""
    from collections import Counter
    n, seen, out = Counter(lines), set(), []
    for l in lines:
        if l not in seen:
            seen.add(l)
            out.append(f"{l} ×{n[l]}" if n[l] > 1 else l)
    return out


def cmd_look(a):
    with box_lock(a.host, "look", queue=queue_wanted(a)) as lk:
        try:
            rc = look(a)
        except RuntimeError as e:
            if not str(e).startswith("no window titled"):
                raise
            logger.error("look: %s", e)             # click-offscreen: one line, not a traceback
            print(f"desktape: look: {e}", file=sys.stderr)
            return 1
        lk.status(state="ok", step="look", strikes=0, error=None, history=[], stuck=None)   # D4: looking clears strikes
        return rc


def look(a):
    run_dir = new_run_dir("look", "adhoc")
    cua = Cua(a.host, os.path.join(run_dir, "audit.jsonl"))
    mac_ocr_out = None
    try:
        r = Runner(cua, "test")
        want = window_title(a)       # win-hotkey-guard D2: `--window '{title, suffix: true, app}'`, as focus takes it
        if isinstance(want, str) and want.lstrip().startswith("{"):    # focus-window-id: main() parses --window
            want = yaml.safe_load(want)
        r.focus(want)
        r.snapshot()
        reread = read_page_again(r)
        if a.ocr and cua.mac:                    # macOS reads the window through this connection (macos-target D4)
            mac_ocr_out = ocr_lines(a.host, cua, r.win)
    finally:
        cua.close()
    title = r.title or window_name(window_title(a))
    amap = load_map(a.map)
    state = os.path.join(RUNS, ".look", re.sub(r"[^\w.-]+", "_", window_name(window_title(a)))
                         + ("-text" if a.text else "") + ".txt")
    lines, hidden, unchanged = look_lines(r.tree, None if a.all else ignores(amap, a.host), full=a.full,
                                          texts=a.text, new=a.new, grep=a.grep, state=state)
    what = "tree lines" if a.full else "elements and dialogs" + (" and texts" if a.text else "")
    where = "the map's ignore regions and the menu bar" if cua.mac else "the map's ignore regions"
    extra = (f", {hidden} hidden by {where} (--all shows them)" if hidden else "") + \
            (f", {unchanged} unchanged since the last look left out" if unchanged is not None else "")
    logger.debug("look %s: %d lines printed, %d hidden, unchanged %s", title, len(lines), hidden, unchanged)
    print(f"# {title}: {len(lines)} {what}{extra}")
    if r.same_title:                     # focus-window-id: which of the same-titled windows this was
        print(f"# window {r.win['window_id']}, pid {r.win['pid']}; {len(r.same_title)} other windows have this title: "
              f"{same_title_ids(r.same_title)} (pick one with --window '{{title: ..., window_id: N}}')")
    if r.blocked_by:
        print(f"# not in front: {r.blocked_by}")
    other = linux_other_window(r.tree, title) if getattr(cua, "linux", False) else None
    if other:
        print(f"# the tree is of the program's window {other!r}, not {title!r}: {LINUX_OTHER_WINDOW}")
    if reread:
        print("# a browser window: read twice, as its page tree comes after the first read" if has_page(r.tree) else
              "# a browser window with no page tree on two reads: " + BROWSER_HIDDEN_HINT)
    print("\n".join(lines))
    if a.ocr:
        o = mac_ocr_out if mac_ocr_out is not None else ocr_lines(a.host)
        print(f"\n# OCR: {len(o)} lines (x,y text)")
        print("\n".join(o))
    return 0


def queue_wanted(a):
    """fast-box-use D5: seconds to wait in line, or None: `--wait-queue` or DESKTAPE_QUEUE=1, up to --queue-max."""
    if not (getattr(a, "wait_queue", False) or os.environ.get("DESKTAPE_QUEUE") == "1"):
        return None
    return parse_duration(getattr(a, "queue_max", None) or "60m")


# ---- wait on the controller (fast-box-use D1-D3) --------------------------------------------------

WAIT_EVERY = 10.0       # D1: seconds between two polls
WAIT_EVERY_MIN = 2.0
WAIT_TIMEOUT = 30 * 60.0


def wait_condition(a, amap):
    """D2: ("for" | "gone", selector dict) or ("window", None) from `--for`, `--gone` and `--window`."""
    given = [k for k in ("for_", "gone") if getattr(a, k, None)]
    if len(given) > 1:
        raise SystemExit("wait: give --for or --gone, not both")
    if not given:
        if not a.window:
            raise SystemExit("wait: give --for SEL, --gone SEL, or --window TITLE alone")
        return "window", None
    kind = "for" if given[0] == "for_" else "gone"
    raw = getattr(a, given[0])
    v = yaml.safe_load(raw) if raw.lstrip().startswith(("{", "[")) else raw
    step, _ = resolve({"expect" if kind == "for" else "absent": v}, amap)
    sel = next(iter(step.values()))
    sel = sel if isinstance(sel, dict) else {"label": sel}
    check_selectors([(step, None)])
    return kind, sel


def wait_limits(a):
    """D1, D2: the poll interval and the timeout, in seconds, within their limits."""
    num = lambda t: float(t) if re.fullmatch(r"\d+(\.\d+)?", str(t).strip()) else parse_duration(t)
    every, timeout = num(a.every), parse_duration(a.timeout)
    if every < WAIT_EVERY_MIN:
        raise SystemExit(f"wait: --every is at least {WAIT_EVERY_MIN:.0f} s")
    if not 0 < timeout <= BOOK_MAX:
        raise SystemExit(f"wait: --timeout is more than 0 and at most {BOOK_MAX / 3600:.0f} h")
    return every, timeout


def wait_poll(make, title, kind, sel):
    """D1: one read on a new connection. Returns (the condition holds, the tree read or None)."""
    cua = make()
    try:
        r = Runner(cua, "test")
        r.focus({**title, "timeout": 1} if isinstance(title, dict) else {"title": title, "timeout": 1})
        if kind == "window":
            return True, None
        r.snapshot()
        hit = r.find(sel.get("label"), sel.get("role"), sel.get("prefix", False), sel.get("nth", 1),
                     id=sel.get("id"), field=sel.get("field"))
        if kind == "for":
            return hit is not None, r.tree
        return (hit is None and not getattr(r, "busy", False)), r.tree
    finally:
        cua.close()


def wait_loop(poll, every, timeout, now=time.time, sleep=time.sleep):
    """D1: poll until the condition holds or the timeout. A failed poll is "not yet", warned once per kind.
    Returns (held, seconds, polls, the last tree read)."""
    start, polls, last, warned = now(), 0, None, set()
    while True:
        polls += 1
        try:
            held, tree = poll()
        except Exception as e:
            held, tree = False, None
            why = type(e).__name__ + (": no window" if str(e).startswith("no window titled") else "")
            if why not in warned:
                warned.add(why)
                logger.warning("wait: not yet (%s); polling on every %.0f s", str(e)[:200], every)
        if tree is not None:
            last = tree
        took = now() - start
        if held:
            logger.info("wait: the condition held after %.0f s and %d polls", took, polls)
            return True, took, polls, last
        if took + every > timeout:
            logger.info("wait: timed out after %.0f s and %d polls", took, polls)
            return False, took, polls, last
        sleep(every)


def cmd_wait(a):
    amap = load_map(a.map)
    kind, sel = wait_condition(a, amap)
    every, timeout = wait_limits(a)
    title = window_title(a)
    what = f"window {title!r}" if kind == "window" else \
        f"{'--for' if kind == 'for' else '--gone'} {sel_name(sel)!r}" + (f" in {title!r}" if a.window else "")
    with box_lock(a.host, f"wait {what}", queue=queue_wanted(a)) as lk:
        run_dir = new_run_dir("wait", "adhoc")
        audit = os.path.join(run_dir, "audit.jsonl")
        lk.status(state="running", step=f"wait {what}")
        held, took, polls, last = wait_loop(lambda: wait_poll(lambda: Cua(a.host, audit), title, kind, sel),
                                            every, timeout)
        lk.status(state="ok" if held else "failed", step=f"wait {what}", error=None if held else "wait timed out")
    if held:
        print(f"ok: {what} after {took:.0f} s ({polls} polls)")
        return 0
    near = nearest_labels(last or "", sel.get("label"), sel.get("role")) if sel and sel.get("label") else []
    limit = f"{timeout / 60:.0f} min" if timeout >= 120 else f"{timeout:.0f} s"
    print(f"TIMEOUT: {what} did not happen within {limit} ({polls} polls)"
          + (f"; nearest: {', '.join(near)}" if near else "") + f"\nrun folder: {run_dir}")
    return 1


def append_step(tape_path, step):
    """Append one step to the tape's `steps:` list, keeping the file's comments (steps must be last)."""
    tape = yaml.safe_load(open(tape_path, encoding="utf-8"))
    if list(tape)[-1] != "steps":
        raise ValueError(f"{tape_path}: `steps:` must be the last key to append to it")
    item = yaml.safe_dump(step, default_flow_style=True, allow_unicode=True, width=1000).strip()
    with open(tape_path, "a", encoding="utf-8") as f:
        f.write(f"  - {item}\n")
    if yaml.safe_load(open(tape_path, encoding="utf-8"))["steps"][-1] != step:
        raise RuntimeError(f"{tape_path}: the appended step did not read back equal")


def act_steps_given(args):
    """act-several-steps D1: each argument one YAML step; an argument that is a list adds its steps."""
    steps = []
    for arg in args:
        v = yaml.safe_load(arg)
        for st in (v if isinstance(v, list) else [v]):
            if not isinstance(st, dict) or len(st) != 1:
                raise SystemExit(f"act: give steps of one key each, e.g. 'click: \"@plugins.add_plugin\"' (got {arg!r})")
            steps.append(st)
    if not steps:
        raise SystemExit("act: give at least one step")
    return steps


def cmd_act(a):
    steps = act_steps_given(a.step if isinstance(a.step, list) else [a.step])
    tape = yaml.safe_load(open(a.append, encoding="utf-8")) if a.append else {}
    map_name = a.map or tape.get("map")
    amap = load_map(map_name)
    values, uploads = parse_vars(a.var)
    values = tape_values(tape.get("vars"), values, uploads)
    items = []
    for step in steps:                                  # every step resolved before the first runs (D1)
        s, entry = resolve(step, amap)                  # the tape keeps ${name}; the step acts with the value
        items.append((step, substitute(s, values), entry))
    deny = deny_entries(amap)
    label = " ".join(a.step if isinstance(a.step, list) else [a.step])
    with box_lock(a.host, f"act {label}", exclusive=getattr(a, "exclusive", False), queue=queue_wanted(a)) as lk:
        if uploads:
            up = upload_vars(a.host, uploads, values)
            items = [(step, substitute(resolve(step, amap)[0], up), entry) for step, _, entry in items]
        return act_steps(a, items, amap, deny, lk, tape)


def act_step(a, step, amap, s, entry, deny, lk=None, tape=None):
    """One step (the shape the selftests and older callers use)."""
    return act_steps(a, [(step, s, entry)], amap, deny, lk, tape)


def act_steps(a, items, amap, deny, lk=None, tape=None):
    """act-several-steps: the steps in order on one connection and one focus; the first failure stops the rest."""
    descs = [json.dumps(step, ensure_ascii=False)[:120] for step, _, _ in items]
    if lk:
        cur = lk.read() or {}
        if (cur.get("strikes") or 0) >= STRIKES:     # step-effect-check D4: no fourth blind step
            print(f"STUCK: {cur['strikes']} failed steps in a row on {a.host}; run `look` before the next `act`.\n"
                  f"report: {cur.get('stuck')}")
            return 4
        lk.status(state="running", step=descs[0])
    run_dir = new_run_dir("act", "adhoc")
    cua = Cua(a.host, os.path.join(run_dir, "audit.jsonl"))
    if lk:
        cua.on_blocked = lambda tool, args, waited: lk.status(state="blocked", error=f"{tool} did not answer "
                                                              f"within {waited:.1f} s")
    check_selectors([(s, None) for _, s, _ in items])
    r = Runner(cua, "test")
    r.deny = deny                        # replay-guards D1: an agent learning a flow cannot click it either
    # step-outcome-check D4: act names unplanned windows as run does; the tape given with --append plans some
    plan = [(s, None) for _, s, _ in items] + ([({"focus": a.window}, None)] if a.window else [])
    r.planned = expected_dialogs(tape or {}, amap, plan)
    r.failure_words += (amap or {}).get("failure_words") or []
    r.failure_ignore = (amap or {}).get("failure_ignore") or []
    r.failure_lines = (amap or {}).get("failure_lines", True) is not False
    done, n = [], len(items)
    try:
        kind, arg = next(iter(items[0][1].items()))
        if "focus" not in items[0][1] and kind != "open_file" and not (isinstance(arg, dict) and arg.get("into")):
            # an `into` step goes to the window in front; its owner may be blocked by a modal (data-driven-import)
            try:
                r.focus(a.window or (amap["window"] if amap else "Claude"))
            except Exception as e:        # the focus, before any step ran: the first step's failure
                return act_failed(a, r, run_dir, amap, lk, 0, items, descs, e)
        for i, (step, s, entry) in enumerate(items):
            if lk and i:
                lk.status(state="running", step=descs[i])
            try:
                r.step(s)
            except Exception as e:
                return act_failed(a, r, run_dir, amap, lk, i, items, descs, e)
            done.append(step)
            if lk:
                passed(lk, descs[i])
            print(f"ok: {json.dumps(step, ensure_ascii=False)}")
        if getattr(a, "new", False):
            act_new_lines(a, r, amap)
    finally:
        cua.close()
        if a.append and done:             # D2: what passed, also when a later step failed
            for step in done:
                append_step(a.append, step)
            print(f"appended {len(done)} step{'s' if len(done) > 1 else ''} to {a.append}")
    return 0


def act_failed(a, r, run_dir, amap, lk, i, items, descs, e):
    """The failing step's repair bundle, strike and output; the steps after it named as not run."""
    step, s, entry = items[i]
    if r.win is not None:
        try:
            r.snapshot()
        except Exception as e2:
            logger.warning("no snapshot for the repair bundle: %s", e2)
    p = repair_bundle(os.path.join(run_dir, "repair.md"), "act", i, step, s, entry, e, r.tree,
                      ignores(amap, a.host))
    where = f" (step {i + 1} of {len(items)})" if len(items) > 1 else ""
    print(f"FAILED{where}: {e}\nrepair bundle: {p}")
    for later, _, _ in items[i + 1:]:
        print(f"not run: {json.dumps(later, ensure_ascii=False)}")
    if isinstance(e, ProgramFailure):            # step-outcome-check D5: the program said so; say it now
        alert(f"desktape {a.host}: {e}")
    if lk:
        st = strike(lk, a.host, descs[i], e, run_dir, r.tree, ignores(amap, a.host))
        if st["state"] == "stuck":
            print(f"STUCK: {st['strikes']} failed steps in a row; report: {st['stuck']}")
    if getattr(a, "new", False) and r.win is not None and getattr(r, "tree", None):
        act_new_lines(a, r, amap)
    return 1


def act_new_lines(a, r, amap):
    """act-several-steps D3: what `look --new` would print now, from the tree the act read last; the look state is
    left for the next `look --new`."""
    if r.win is None or not r.title:
        print("# --new: no window was focused (an `into` or `open_file` step works on the window in front)")
        return
    try:
        if not r.kept(getattr(r, "read_mark", None)):
            r.snapshot()                   # the last read is older than the last action
    except Exception as e:
        logger.warning("act --new: the window could not be read again (%s); not printed", e)
        print(f"# {r.title}: not read again ({e})")
        return
    state = os.path.join(RUNS, ".look", re.sub(r"[^\w.-]+", "_", r.title) + ".txt")
    lines, hidden, unchanged = look_lines(r.tree, ignores(amap, a.host), new=True, state=state)
    print(f"# {r.title}: {len(lines)} new or changed, {unchanged} unchanged since the last look")
    if lines:
        print("\n".join(lines))


def utc_iso(t):
    """Wall-clock time in UTC to the millisecond, for lining two recordings up (screen-record)."""
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(t % 1 * 1000):03d}Z"


RECORD_MAX = 3600.0


LIVENESS_EVERY = 60.0      # record-liveness: seconds between two size checks of a running recording


def capture_failed(said):
    """record-liveness: the driver answers start_recording with "✅ Recording started" even when its video capture did not
    start (measured on Windows without ffmpeg: "⚠️ Video capture failed (per-turn JSON+screenshot still running)").
    Returns the driver's words from that warning on, or None."""
    i = (said or "").find("Video capture failed")
    return " ".join(said[i:].split())[:300] if i >= 0 else None


class Liveness:
    """record-liveness: is the recording on the target still growing? `check()` reads its size at most once per
    `every` seconds; once the file has been seen, a size that did not grow since the last read (or the file gone) marks
    it dead, for good. A file not seen yet is only a warning: a recorder may write it late, and one that did not start
    says so in its own answer (`capture_failed`). A probe that fails (SSH) is a warning too: the recorder is not judged
    by the network."""

    def __init__(self, target, path, every=None, clock=time.time):
        self.t, self.path, self.clock = target, path, clock
        self.every = float(every or os.environ.get("DESKTAPE_LIVENESS_EVERY") or LIVENESS_EVERY)
        now = clock()
        self.size, self.last_grew, self.due, self.dead, self._stop = None, now, now + self.every, None, None
        self.alerted = False

    def check(self):
        now = self.clock()
        if self.dead or now < self.due:
            return self.dead
        self.due = now + self.every
        try:
            size = self.t.size(self.path)
        except Exception as e:
            logger.warning("liveness: could not read the size of %s (%s); not judged this time", self.path, e)
            return None
        if size is not None and (self.size is None or size > self.size):
            logger.debug("liveness: %s grew %s -> %s bytes", self.path, self.size, size)
            self.size, self.last_grew = size, now
            return None
        if size is None and self.size is None:
            logger.warning("liveness: %s is not there yet; judged once it has been seen", self.path)
            return None
        self.dead = (f"recording stopped growing at {time.strftime('%H:%M:%S', time.localtime(self.last_grew))}"
                     + (f" ({size} bytes)" if size is not None else f" (no file at {self.path})"))
        logger.error("liveness: %s", self.dead)
        return self.dead

    def watch(self, on_dead):
        """Check from a background thread, so a long step cannot hide a dead recorder; `on_dead(text)` runs once."""
        self._stop = threading.Event()

        def loop():
            while not self._stop.wait(1.0):
                if self.check():
                    on_dead(self.dead)
                    return
        threading.Thread(target=loop, name="liveness", daemon=True).start()

    def stop(self):
        if self._stop:
            self._stop.set()

    def summary(self):
        return {"last_grew": utc_iso(self.last_grew), "bytes_seen": self.size, "dead": self.dead}


SEGMENT_SECONDS = 240.0   # record-segments: the driver's recorder died at minute 5-6 three times; a segment ends before
MIN_VIDEO_BYTES = 4096    # record-fail-loud: a crashed recorder left a 48-byte file (a header only); below this, no video
GONE = "driver connection lost (the driver daemon exited?)"


class Segments:
    """record-segments: one recording on the target as numbered segments `seg-001`, `seg-002`, … under `rec_dir`.
    `tick()` (on the thread that makes the driver calls) ends a segment after `length` seconds, or at once when its
    file stops growing, and starts the next; `join()` puts the parts together on the target, as `recording.mp4` in
    `rec_dir`, with ffmpeg's concat (no re-encoding). Times are seconds since the first segment's start."""

    def __init__(self, cua, t, rec_dir, start_args=None, length=None, every=None, clock=time.time, on_dead=None):
        self.cua, self.t, self.rec_dir, self.clock = cua, t, rec_dir, clock
        self.sep = "/" if getattr(t, "posix", t.mac) else "\\"
        self.args = dict(start_args or {})
        self.length = float(length or os.environ.get("DESKTAPE_SEGMENT_SECONDS") or SEGMENT_SECONDS)
        self.every, self.on_dead = every, on_dead
        self.parts, self.cur, self.lv, self.t0 = [], None, None, None

    def start(self):
        """Start the next segment; raises when the driver says its video capture did not start."""
        n = len(self.parts) + 1
        d = f"{self.rec_dir}{self.sep}seg-{n:03d}"
        t = self.clock()
        _, said = self.cua.call("start_recording", {**self.args, "output_dir": d, "record_video": True})
        if capture_failed(said):
            try:
                self.cua.call("stop_recording", {})
            except Exception as e:
                logger.warning("stop_recording after a failed start: %s", e)
            raise RuntimeError(f"the driver did not record video: {capture_failed(said)} "
                               "(on Windows the driver records through ffmpeg: `desktape doctor --video`)")
        if self.t0 is None:
            self.t0 = t
        self.cur = {"n": n, "dir": d, "start": round(t - self.t0, 3), "end": None, "ended_by": None}
        self.parts.append(self.cur)
        self.lv = Liveness(self.t, d + self.sep + "recording.mp4", every=self.every, clock=self.clock)
        logger.info("recording: segment %d started (%s)", n, d)

    def stop(self, why="stop"):
        """End the running segment (a failed stop is logged: the file is judged at join)."""
        if not self.cur or self.cur["end"] is not None:
            return
        try:
            self.cua.call("stop_recording", {})
        except Exception as e:
            logger.warning("stop_recording failed (%s); segment %d may be incomplete", e, self.cur["n"])
            self.cur["stop_failed"] = str(e)[:200]
        end = self.clock() - self.t0
        if self.lv and self.lv.dead:       # it stopped writing when the file stopped growing, not now
            end = min(end, self.lv.last_grew - self.t0)
        self.cur["end"], self.cur["ended_by"] = round(end, 3), why

    def tick(self):
        """Between steps or in a wait loop: a dead or full segment is ended and the next started. Returns the
        liveness text of a segment that died, else None. A closed driver connection (record-fail-loud) ends the
        segment at once, and the next one starts on a new connection; raises when that cannot be opened."""
        if not self.cur:
            return None
        alive = getattr(self.cua, "alive", None)
        if alive and not alive():
            logger.error("recording: segment %d: %s; opening a new connection", self.cur["n"], GONE)
            if self.on_dead:
                self.on_dead(GONE)
            self.cur["end"], self.cur["ended_by"] = round(self.clock() - self.t0, 3), GONE
            if self.lv:
                self.lv.stop()
            try:
                self.cua.revive()
            except Exception as e:
                raise RuntimeError(f"{GONE}, and no new connection: {e}") from None
            self.start()
            return GONE
        dead = self.lv.check() if self.lv else None
        if dead:
            logger.warning("recording: segment %d %s; starting the next", self.cur["n"], dead)
            if self.on_dead:
                self.on_dead(dead)
            self.stop(dead)
            self.start()
            return dead
        if self.clock() - self.t0 - self.cur["start"] >= self.length:
            self.stop("length")
            self.start()
        return None

    @staticmethod
    def _empty(p):
        """record-fail-loud: a segment judged at join to hold no video (under MIN_VIDEO_BYTES, no file, or a file
        ffmpeg cannot read)."""
        return ("bytes" in p and (p["bytes"] or 0) < MIN_VIDEO_BYTES) or bool(p.get("unreadable"))

    def gaps(self):
        """(from, to, why) where nothing was recorded, in seconds since the start: between two segments, and a
        segment that holds no video (record-fail-loud)."""
        out = []
        for a, b in zip(self.parts, self.parts[1:] + [None]):
            if self._empty(a) and a["end"] is not None:
                out.append({"from": a["start"], "to": a["end"], "seconds": round(a["end"] - a["start"], 3),
                            "why": (f"segment {a['n']} cannot be read ({a['bytes']} bytes, {a['unreadable']})"
                                    if a.get("unreadable") else f"segment {a['n']} has no video ({a['bytes']} bytes)")
                                   + (f": {a['ended_by']}" if a["ended_by"] not in ("length", "stop") else "")})
            if b and a["end"] is not None and b["start"] > a["end"]:
                out.append({"from": a["end"], "to": b["start"], "seconds": round(b["start"] - a["end"], 3),
                            "why": "the recorder stopped: " + a["ended_by"] if a["ended_by"] not in ("length", "stop")
                            else "between two segments"})
        return out

    def video_time(self, w):
        """The joined video's time of `w` seconds since the start: the gaps are not in the video."""
        v = 0.0
        for p in self.parts:
            if self._empty(p):                  # left out of the joined video
                if p["end"] is not None and w < p["end"]:
                    return v
                continue
            end = p["end"] if p["end"] is not None else float("inf")
            if w < p["start"]:
                return v
            if w < end:
                return v + w - p["start"]
            v += end - p["start"]
        return v

    def recorded(self):
        return round(sum((p["end"] or 0) - p["start"] for p in self.parts
                         if (p.get("bytes") or 0) >= MIN_VIDEO_BYTES and not p.get("unreadable")), 1)

    def unreadable(self, parts):
        """record-fail-loud: the numbers of the segments whose file the target's ffmpeg cannot open, in one shell
        call. Measured 2026-12-03: a segment cut by a lost driver connection was 20 MB with no moov atom, and the
        concat of all segments failed on it. A probe that answers nothing leaves every segment in (logged)."""
        ff = FFMPEG_MAC if self.t.mac else self.t.ffmpeg()
        if not parts or not ff:
            return set()
        test = "-v error -i seg-{n}/recording.mp4 -map 0:v:0 -c copy -frames:v 1 -f null -"
        nums = [f"{p['n']:03d}" for p in parts]
        if getattr(self.t, "posix", self.t.mac):
            r = self.t.sh(f'cd "{self.rec_dir}" && for n in {" ".join(nums)}; do '
                          f'if {ff} {test.format(n="$n")} >/dev/null 2>&1; then echo "probe $n ok"; '
                          f'else echo "probe $n bad"; fi; done')
        else:
            one = (f'("{self.t.cmd_path(ff)}" {test} >nul 2>&1 && echo probe {{n}} ok || echo probe {{n}} bad)')
            r = self.t.sh(f'cd /d "{self.t.cmd_path(self.rec_dir)}" && (' +
                          " & ".join(one.format(n=n) for n in nums) + ")")
        said = dict((int(m[1]), m[2]) for m in re.finditer(r"probe (\d+) (ok|bad)", r.stdout or ""))
        if len(said) < len(parts):
            logger.warning("recording: the readability probe answered for %d of %d segments; the rest stay in",
                           len(said), len(parts))
        return {n for n, v in said.items() if v == "bad"}

    def join(self):
        """Concatenate the segments' files into `recording.mp4` in `rec_dir`. A segment with no file, and one the
        target's ffmpeg cannot read, is left out (logged); raises when none is left."""
        have = []
        for p in self.parts:
            p["bytes"] = self.t.size(p["dir"] + self.sep + "recording.mp4")
            if p["bytes"] and p["bytes"] >= MIN_VIDEO_BYTES:
                have.append(p)
            else:
                logger.warning("recording: segment %d has no video (%s); left out", p["n"],
                               f"{p['bytes']} bytes" if p["bytes"] is not None else "no file")
        bad = self.unreadable(have)
        for p in have:
            if p["n"] in bad:
                p["unreadable"] = "ffmpeg cannot open it: the recorder did not finish the file"
                logger.warning("recording: segment %d (%d bytes) cannot be read; left out", p["n"], p["bytes"])
        have = [p for p in have if p["n"] not in bad]
        if not have:
            raise RuntimeError("no segment of the recording has a video: " + ", ".join(
                f"seg-{p['n']:03d} " + (f"{p['bytes']} bytes" if p["bytes"] is not None else "no file")
                + (", unreadable" if p.get("unreadable") else "") for p in self.parts))
        out = self.rec_dir + self.sep + "recording.mp4"
        # the list names the parts relative to itself: a profile path may hold a character cmd's echo would mangle
        if getattr(self.t, "posix", self.t.mac):
            lst = "".join(f"file 'seg-{p['n']:03d}/recording.mp4'\\n" for p in have)
            ff = FFMPEG_MAC if self.t.mac else self.t.ffmpeg()
            r = self.t.sh(f'cd "{self.rec_dir}" && printf "{lst}" > parts.txt && {ff} -y -loglevel error '
                          f'-f concat -i parts.txt -c copy recording.mp4')
        else:
            lst = " & ".join(f"echo file 'seg-{p['n']:03d}/recording.mp4'" for p in have)
            r = self.t.sh(f'cd /d "{self.t.cmd_path(self.rec_dir)}" && ({lst}) > parts.txt && '
                          f'"{self.t.cmd_path(self.t.ffmpeg())}" -y -loglevel error '
                          f'-f concat -i parts.txt -c copy recording.mp4')
        if r.returncode:
            raise RuntimeError(f"joining the segments failed: {(r.stderr or r.stdout).strip()[-300:]}")
        return out

    def keep(self, rec_rel, local_dir, parts):
        """record-fail-loud: download `parts`' own files into `local_dir` as seg-NNN.mp4 (seg-NNN.unreadable.mp4 for
        one ffmpeg cannot open), so the target's copy can go. Returns the local paths, and whether every one came."""
        got, ok = [], True
        for p in parts:
            dst = os.path.join(local_dir, f"seg-{p['n']:03d}" + (".unreadable" if p.get("unreadable") else "") + ".mp4")
            try:
                self.t.get(f"{rec_rel}/seg-{p['n']:03d}/recording.mp4", dst)
                got.append(dst)
                logger.info("recording: segment %d downloaded to %s", p["n"], dst)
            except Exception as e:
                ok = False
                logger.error("recording: segment %d could not be downloaded: %s", p["n"], e)
        return got, ok

    def summary(self, length=None):
        s = {"segments": [{k: p.get(k) for k in ("n", "start", "end", "ended_by", "bytes", "unreadable", "stop_failed")
                           if k not in ("stop_failed", "unreadable") or p.get(k)} for p in self.parts],
             "recorded_seconds": self.recorded(), "gaps": self.gaps()}
        if length is not None:
            s["run_seconds"] = round(length, 1)
        return s


LOW_COMMIT_MB = 2048      # record-fail-loud: under this much free commit memory a Windows target is warned about
WIN_MEMORY_PS = ("$o = Get-CimInstance Win32_OperatingSystem; $d = (Get-Process cua-driver -ErrorAction SilentlyContinue "
                 "| Measure-Object PagedMemorySize64 -Sum).Sum; "
                 "'{0} {1} {2}' -f [int]($o.FreeVirtualMemory/1024), [int]($o.TotalVirtualMemorySize/1024), [int]($d/1MB)")


def win_memory(t):
    """record-fail-loud: a Windows target's free and total commit memory and the driver daemons' commit, in MB, or
    None. Measured 2026-11-24: commit ran out on a 12 GB VM with a 2 GB page file, and the driver crashed mid-take."""
    if t.posix or t.local:
        return None
    try:
        r = t.sh("powershell -NoProfile -EncodedCommand " + base64.b64encode(WIN_MEMORY_PS.encode("utf-16-le")).decode())
        free, total, driver = (int(x) for x in (r.stdout or "").split()[-3:])
    except Exception as e:
        logger.warning("record: could not read the memory of %s (%s)", t.host, e)
        return None
    m = {"commit_free_mb": free, "commit_limit_mb": total, "driver_commit_mb": driver}
    if free < LOW_COMMIT_MB:
        m["warning"] = (f"only {free} MB of {total} MB commit memory free (the driver daemon holds {driver} MB): "
                        "the recorder or the driver may crash; close programs, restart the daemon, or enlarge the page file")
        logger.warning("record: %s: %s", t.host, m["warning"])
    else:
        logger.info("record: %s has %d MB of %d MB commit memory free; the driver daemon holds %d MB",
                    t.host, free, total, driver)
    return m


def cmd_record(a):
    """screen-record: the target's whole screen, recorded on its own until Ctrl+C, a stop file on the controller,
    or --seconds; acts on nothing and takes no lock, so a run beside it goes on. record-fail-loud: every exit after
    the run folder exists writes summary.json with `ok` and, on a failure, the reason, and returns 1."""
    limit = min(float(a.seconds or RECORD_MAX), RECORD_MAX)
    if a.until_file and os.path.exists(a.until_file):
        raise ValueError(f"record: the stop file {a.until_file} exists already; remove it first")
    t = Target(a.host)
    need_ffmpeg(t, "record")            # a setup error stops before the run folder: nothing was recorded
    run_dir = new_run_dir(a.name or "screen", "record")
    stamp = os.path.basename(run_dir)
    summary = {"record": a.name or "screen", "host": a.host, "ok": False}
    seg = None
    t0 = t1 = t2 = time.time()
    why, deaths, local, error = "error", [], None, None
    try:
        rec_rel = f"desktape/rec/{stamp}"
        rec_dir = t.home() + ("/" + rec_rel if t.posix else "\\" + rec_rel.replace("/", "\\"))
        cua = Cua(a.host, os.path.join(run_dir, "audit.jsonl"))
        t0 = time.time()
        seg = Segments(cua, t, rec_dir, {"include_accessibility_tree": False})
        try:
            try:
                seg.start()
            except RuntimeError as e:
                raise RuntimeError(f"record: {e}") from None
            t1 = t2 = time.time()
            print(f"recording {a.host} since {utc_iso(t0)}; stop with Ctrl+C" +
                  (f", or create {a.until_file}" if a.until_file else "") + f" (at most {limit:.0f} s)", flush=True)
            logger.info("record: %s started (the call took %.2f s), output %s", a.host, t1 - t0, rec_dir)
            memory = win_memory(t)      # after the start: a take script types a few seconds after launching record
            if memory:
                summary["memory"] = memory
            why = "time limit"
            import signal
            old = signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))   # a kill stops it cleanly too
            try:
                while time.time() - t1 < limit:
                    if a.until_file and os.path.exists(a.until_file):
                        why = "stop file"
                        break
                    dead = seg.tick()       # record-segments: a dead segment is followed by the next one
                    if dead:
                        deaths.append(dead)
                        alert(f"desktape {a.host}: record {a.name or 'screen'}: {dead}; recording goes on in a new segment")
                    time.sleep(0.2)
            except KeyboardInterrupt:
                why = "interrupted"
            except Exception as e:          # record-fail-loud: still stop, join and keep what was recorded
                why, error = "error", f"{type(e).__name__}: {e}"
                logger.error("record: %s", error)
            finally:
                signal.signal(signal.SIGTERM, old)
            t2 = time.time()
            seg.stop(why)
        finally:
            cua.close()
        local = os.path.join(run_dir, f"{a.name or 'screen'}.mp4")
        joined = False
        try:
            seg.join()
            t.get(f"{rec_rel}/recording.mp4", local)
            joined = True
        except Exception as e:
            logger.error("record: no video: %s", e)
            error = error or f"no video: {e}"
            local = None
        # record-fail-loud: the video is kept either way. A failed join or download brings the segments' own files
        # here; an unreadable segment comes too (a repair tool may save it). Only then the target's copy goes.
        save = [p for p in seg.parts if (p.get("bytes") or 0) >= MIN_VIDEO_BYTES and (not joined or p.get("unreadable"))]
        files, all_here = seg.keep(rec_rel, run_dir, save)
        if files:
            summary["segment_files"] = files
        if all_here:
            if t.posix:
                t.sh(f'rm -rf "$HOME/{rec_rel}"')      # the whole screen: no copy stays on the target
            else:
                t.sh(f'rmdir /s /q "%USERPROFILE%\\{rec_rel.replace(chr(47), chr(92))}"')
        else:
            summary["kept_on_target"] = rec_dir
            logger.error("record: not every segment came down; the recording stays on the target in %s", rec_dir)
            error = error or f"segments not downloaded; the recording stays on the target in {rec_dir}"
    except Exception as e:
        error = error or f"{type(e).__name__}: {e}"
        logger.error("record: %s", error)
        local = local if local and os.path.exists(local) else None
    summary.update({"stopped_by": why, "recording_started_at": utc_iso(t0), "start_call_seconds": round(t1 - t0, 3),
                    "seconds": round(t2 - t1, 1), "video": local,
                    "bytes": os.path.getsize(local) if local else None})
    if seg:
        summary.update(seg.summary(t2 - t1))
    if not error and deaths and getattr(a, "on_dead", "fail") != "alert":
        error = f"the recording has {len(deaths)} gap(s): " + "; ".join(deaths)
    summary["ok"] = not error
    if error:
        summary["error"] = error
    json.dump(summary, open(os.path.join(run_dir, "summary.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if error:
        print(f"record FAILED: {error} (summary: {os.path.join(run_dir, 'summary.json')})", file=sys.stderr, flush=True)
        alert(f"desktape {a.host}: record {a.name or 'screen'} FAILED: {error}")
    logger.info("record: %s stopped by %s after %.1f s; %s (%s s recorded in %d segments)", a.host, why, t2 - t1,
                local, seg.recorded() if seg else 0, len(seg.parts) if seg else 0)
    return 1 if error else 0


# ---- target-pairing: a controller's own key on a target, and taking it back --------------------------------

PAIR_OPTS = "no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty"
# D2: LAN only. Python knows the private ranges; these private-looking ones are not a LAN (documentation, benchmark,
# IETF); a tailnet (100.64/10) and a public address are not private at all
VPN_NET = "100.64.0.0/10"      # target-setup-guide: shared address space, used by Tailscale and other VPNs
VIRTUAL_IFACES = ("docker", "br-", "veth", "virbr", "cni", "flannel", "podman", "lxc", "vmnet", "vboxnet")
GUIDE_URL = "https://github.com/itlinekft/aiplus-desktape/blob/main/docs/setup-target.md"
NOT_LAN = ("0.0.0.0/8", "192.0.0.0/24", "192.0.2.0/24", "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24")
NAME_OK = re.compile(r"[A-Za-z0-9_.-]+")


def pair_key(name):
    if not NAME_OK.fullmatch(name):
        raise ValueError(f"pair: a target name is letters, digits, '.', '_' or '-', not {name!r}")
    return os.path.expanduser(f"~/.ssh/desktape_{name}_ed25519")


def controller_name():
    import socket
    return re.sub(r"[^A-Za-z0-9_.-]", "-", socket.gethostname().split(".")[0]) or "controller"


def pair_comment(name):
    return f"desktape-pair-{name}@{controller_name()}"


def pairable(ip, vpn=True):
    """A local-network address, or (target-setup-guide, owner 2026-11-07: "lokális hálózat és VPN is") a VPN one."""
    a = ipaddress.ip_address(ip)
    if a.is_loopback or a.is_link_local or any(a in ipaddress.ip_network(n) for n in NOT_LAN):
        return False
    return (a.is_private and not a.is_reserved) or (vpn and a in ipaddress.ip_network(VPN_NET))


def lan_addresses(text=None, vpn=True):
    """The controller's local-network and VPN IPv4 addresses (target-pairing D2), without container bridges."""
    if text is None:
        cmd = ["ipconfig"] if os.name == "nt" else ["ifconfig"] if sys.platform == "darwin" else ["ip", "-4", "-o", "addr"]
        try:
            text = subprocess.run(cmd, capture_output=True, text=True, errors="replace").stdout
        except OSError as e:
            logger.warning("pair: could not list this machine's addresses (%s): %s", " ".join(cmd), e)
            text = ""
    found = []
    for line in text.splitlines():
        m = re.match(r"\s*\d+:\s+(\S+)\s+inet\s", line)        # `ip -o addr`: the interface is named on the line
        if m and m.group(1).startswith(VIRTUAL_IFACES):
            continue
        for ip in re.findall(r"(?:inet |IPv4[^:]*:\s*)(\d+\.\d+\.\d+\.\d+)", line):
            if pairable(ip, vpn) and ip not in found:
                found.append(ip)
    return found


def pair_line(pub, addrs, comment):
    """The one authorized_keys line a target accepts (target-pairing D2)."""
    kind, blob = pub.split()[:2]
    if kind != "ssh-ed25519":
        raise ValueError(f"pair: expected an ed25519 key, got {kind}")
    if not addrs:
        raise ValueError("pair: this machine has no local-network or VPN address to put in from=; give --from")
    return f'from="{",".join(addrs)}",{PAIR_OPTS} {kind} {blob} {comment}'


def write_profile(path, name, profile):
    """Add a target to the targets file, keeping a copy of the old file (target-pairing D3)."""
    doc = (yaml.safe_load(open(path, encoding="utf-8")) or {}) if os.path.exists(path) else {}
    targets = doc.setdefault("targets", {}) or {}
    doc["targets"] = targets
    if name in targets:
        return False
    targets[name] = profile
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        shutil.copyfile(path, path + ".bak")
    with open(path, "w", encoding="utf-8") as f:
        f.write("# desktape targets on this controller (not in git); `desktape.py pair` adds to it.\n")
        yaml.safe_dump(doc, f, allow_unicode=True, sort_keys=False)
    return True


def remove_profile(path, name):
    doc = yaml.safe_load(open(path, encoding="utf-8")) or {}
    if name not in (doc.get("targets") or {}):
        return False
    shutil.copyfile(path, path + ".bak")
    del doc["targets"][name]
    if doc.get("default") == name:
        doc["default"] = None
    with open(path, "w", encoding="utf-8") as f:
        f.write("# desktape targets on this controller (not in git); `desktape.py pair` adds to it.\n")
        yaml.safe_dump(doc, f, allow_unicode=True, sort_keys=False)
    return True


def fingerprint(pub_path):
    return subprocess.run(["ssh-keygen", "-lf", pub_path], capture_output=True, text=True).stdout.strip()


def cmd_pair(a):
    """target-pairing: the controller half. Nothing reaches the target until a person accepts the printed line."""
    if a.accept:                         # the target half, run ON the target by its user (or Claude there)
        line = open(a.accept[1:], encoding="utf-8-sig").read() if a.accept.startswith("@") else a.accept
        path, fp, comment, replaced = accept_pair(line)          # @file: PowerShell 5.1 mangles the line's quotes
        print(f"accepted: {comment}\nfingerprint: {fp}  (compare it with the one the controller printed)\n"
              f"written to: {path}" + (" (replacing its earlier line)" if replaced else ""))
        print("Undo on the controller: desktape.py unpair <name>; or remove the line ending in "
              f"' {comment}' from that file")
        return 0
    if not a.name:
        raise ValueError("pair: give the target's NAME (or --accept LINE on the target)")
    key = pair_key(a.name)
    if a.check:
        host, _ = choose_target(None, a.name)
        SSH_OPTS[host] = SSH_OPTS.get(host, []) + ["-o", "StrictHostKeyChecking=accept-new"]   # first contact: learn the key
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", *ssh_opts(host), host, "echo ok"], capture_output=True, text=True)
        if r.stdout.strip() != "ok":
            print(f"FAILED: key login to {a.name} ({host}): {r.stderr.strip()[-300:] or r.returncode}")
            return 1
        kh = subprocess.run(["ssh-keygen", "-F", host.split("@")[-1]], capture_output=True, text=True).stdout
        print(f"key login to {a.name} ok; its host key is now known ({len(kh.splitlines()) and 'recorded in known_hosts'})")
        run_dir = new_run_dir("pair-check", "adhoc")
        cua = Cua(host, os.path.join(run_dir, "audit.jsonl"))
        try:
            wins = [w for w in cua.call("list_windows", {})[0].get("windows", []) if w.get("title")]
        finally:
            cua.close()
        print(f"the driver on {a.name} answers: {len(wins)} titled windows")
        return 0
    if not os.path.exists(key):
        os.makedirs(os.path.dirname(key), exist_ok=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", pair_comment(a.name), "-f", key], check=True)
        logger.info("pair: made %s", key)
    else:
        print(f"# {key} exists: reused (pairing again, for example after the addresses changed)")
    addrs = a.from_addr.split(",") if a.from_addr else lan_addresses(vpn=not a.no_vpn)
    pub = open(key + ".pub", encoding="utf-8").read()
    line = pair_line(pub, addrs, pair_comment(a.name))
    path = targets_path()
    print(f"key: {key}\nfingerprint: {fingerprint(key + '.pub')}")
    if a.host:
        profile = {"host": a.host, "user": a.user, "identity": key.replace(os.path.expanduser("~"), "~", 1),
                   "os": a.os, "label": a.label or f"paired from {controller_name()}",
                   "paired": time.strftime("%Y-%m-%d %H:%M")}
        profile = {k: v for k, v in profile.items() if v}
        added = write_profile(path, a.name, profile)
        print(f"target {a.name!r} " + (f"added to {path}" if added else f"is already in {path}: left as it is"))
    else:                                  # target-setup-guide D3: the address comes back in the target's report
        print(f"target {a.name!r}: no --host yet, so not added to {path}; when the target's report gives its address:\n"
              f"  desktape.py pair {a.name} --host <user>@<address> --os <windows|macos>")
    oses = [a.os] if a.os else ["windows", "macos"]
    print(f"\nThe quick way, on {a.name} itself (target-installer): paste ONE command into a normal "
          + ("PowerShell window (not as administrator)" if oses == ["windows"] else "Terminal" if oses == ["macos"]
             else "PowerShell window (Windows, not as administrator) or Terminal (Mac)")
          + ". It downloads the setup script of this desktape version, checks it against this computer's own copy, "
            "shows the plan and the key's fingerprint and asks once, then sets the machine up: one UAC approval on "
            "Windows; on a Mac, Remote Login and the permissions stay the person's.\n")
    for o in oses:
        print(f"[{o}]\n{setup_command(o, line)}\n")
    print(f"Or paste this to the Claude on {a.name} (Claude Code, or Claude Desktop's Code tab):\n")
    print(setup_request(a.name, line, oses))
    print(f"\nBy hand instead: accept this ONE line (the target's own `pair --accept`, or the user's authorized_keys):"
          f"\n\n{line}\n")
    print(f"\nThen: desktape.py pair {a.name} --check      Undo: desktape.py unpair {a.name}")
    return 0


def plugin_version():
    """The plugin's version, from its manifest: the release tag the setup scripts are downloaded from."""
    try:
        return json.load(open(os.path.join(HERE, ".claude-plugin", "plugin.json"), encoding="utf-8"))["version"]
    except (OSError, ValueError, KeyError) as e:
        logger.warning("no plugin version in .claude-plugin/plugin.json: %s", e)
        return "main"


SETUP_FILES = {"windows": ["windows/setup-target.ps1"], "macos": ["macos/setup-target.sh", "macos/cua-setup.sh"]}
RAW_URL = "https://raw.githubusercontent.com/itlinekft/aiplus-desktape"


def file_sha256(rel):
    return hashlib.sha256(open(os.path.join(HERE, rel), "rb").read()).hexdigest()


def setup_command(osname, line, version=None):
    """target-installer D2: one command for the target that downloads the setup script of this desktape release,
    checks it against this controller's own copy (SHA-256), and runs it with the pairing line base64-encoded."""
    tag = f"v{version or plugin_version()}"
    b64 = base64.b64encode(line.encode("ascii")).decode()
    if osname == "windows":
        rel = SETUP_FILES["windows"][0]
        return (f"$d=\"$env:USERPROFILE\\desktape\"; New-Item -ItemType Directory -Force $d | Out-Null; "
                "[Net.ServicePointManager]::SecurityProtocol='Tls12'; "
                f"Invoke-WebRequest {RAW_URL}/{tag}/{rel} -OutFile $d\\setup-target.ps1 -UseBasicParsing; "
                f"if ((Get-FileHash $d\\setup-target.ps1).Hash -eq '{file_sha256(rel)}') "
                f"{{ powershell -NoProfile -ExecutionPolicy Bypass -File $d\\setup-target.ps1 -Pair {b64} }} "
                "else { 'STOP: the download is not the same as the controller copy; nothing was run' }")
    sums = " ".join(f"'{file_sha256(r)}  {os.path.basename(r)}'" for r in SETUP_FILES["macos"])
    gets = " && ".join(f"curl -fsSLO $u/{os.path.basename(r)}" for r in SETUP_FILES["macos"])
    return (f"mkdir -p ~/desktape && cd ~/desktape && u={RAW_URL}/{tag}/macos && {gets} && "
            f"printf '%s\\n' {sums} | shasum -a 256 -c - && bash setup-target.sh --pair {b64}")


def setup_request(name, line, oses=("windows", "macos")):
    """target-setup-guide: the request a person pastes into the Claude on the new target (Hungarian first);
    target-installer: the quick way first, a dry run, one yes, then the run."""
    cmds = "\n".join(f"[{o}] {setup_command(o, line)}" for o in oses)
    return (f"---\nÁllítsd be ezt a gépet desktape-célgépnek ({name}) ezen az útmutatón: {GUIDE_URL}\n"
            "A gyors út a telepítő script: a gép rendszeréhez illő parancsot futtasd (Windowson PowerShellben), "
            "előbb úgy, hogy a -Pair érték után beírod: -DryRun (Macen --dry-run). Mutasd meg a tervet és a kulcs "
            "ujjlenyomatát, és egyetlen igen után futtasd -Yes (Macen --yes) kapcsolóval. A UAC-ot és a Mac "
            "engedélyeit én hagyom jóvá.\n\n"
            f"{cmds}\n\n"
            "Ha a script nem megy, lépésenként az útmutató szerint; minden lépés előtt mutasd meg, mit futtatsz és "
            "honnan, és kérdezz meg. A vezérlő párosító sora, pontosan ezt fogadd el:\n\n"
            f"{line}\n\n"
            "A végén írd ki az útmutató szerinti jelentést (gépnév, felhasználó, címek, fingerprint), azt viszem "
            "vissza a vezérlőhöz.\n"
            f"(English: set this computer up as a desktape target following {GUIDE_URL}; the quick way is the setup "
            "command above, first with -DryRun / --dry-run after the -Pair value, then after one yes with -Yes / --yes; "
            "otherwise step by step, "
            "show and ask before each step; accept exactly the line above; end with the guide's report.)\n---")


PAIR_LINE = re.compile(r'from="([0-9.,]+)",' + re.escape(PAIR_OPTS) +
                       r' ssh-ed25519 ([A-Za-z0-9+/]+=*) (desktape-pair-[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+)')


def check_pair_line(line):
    """The target half (target-pairing §2): only the exact line `pair` prints is accepted. Returns (addresses,
    the key's SHA256 fingerprint, the comment); raises ValueError naming what is wrong."""
    m = PAIR_LINE.fullmatch(line.strip())
    if not m:
        raise ValueError("pair --accept: not a desktape pairing line (from=\"<LAN addresses>\"," + PAIR_OPTS +
                         " ssh-ed25519 <key> desktape-pair-<name>@<controller>); nothing written")
    addrs, blob, comment = m.group(1).split(","), m.group(2), m.group(3)
    for ip in addrs:
        try:
            ok = pairable(ip)
        except ValueError:
            raise ValueError(f"pair --accept: {ip!r} in from= is not an address; nothing written")
        if not ok:
            raise ValueError(f"pair --accept: {ip} is not a local-network or VPN address; nothing written")
    raw = base64.b64decode(blob)
    if raw[4:15] != b"ssh-ed25519":
        raise ValueError("pair --accept: the key inside is not an ed25519 key; nothing written")
    fp = "SHA256:" + base64.b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")
    return addrs, fp, comment


def windows_admin():
    """Is this Windows user in Administrators? Then OpenSSH reads administrators_authorized_keys instead."""
    out = subprocess.run(["whoami", "/groups", "/fo", "csv"], capture_output=True, text=True, errors="replace").stdout
    return "S-1-5-32-544" in out


def accept_pair(line, path=None):
    """Append the controller's line to this user's own authorized_keys, replacing an earlier line with the same
    comment (pairing again after an address change). Returns (path, fingerprint, comment, replaced)."""
    addrs, fp, comment = check_pair_line(line)
    if sys.platform == "win32" and windows_admin():
        raise ValueError("pair --accept: this Windows user is an administrator; its SSH keys live in "
                         "%ProgramData%\\ssh\\administrators_authorized_keys, which needs an admin. desktape pairs "
                         "standard users only; nothing written")
    path = path or os.path.join(os.path.expanduser("~"), ".ssh", "authorized_keys")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    old = open(path, encoding="utf-8", errors="replace").read().splitlines() if os.path.exists(path) else []
    keep = [l for l in old if (l.split() or [""])[-1] != comment]
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(keep + [line.strip()]) + "\n")
    logger.info("pair --accept: %s for %s from %s into %s", fp, comment, ",".join(addrs), path)
    return path, fp, comment, len(old) - len(keep)


def remove_line_cmd(os_name, comment):
    """The command that takes the paired line out of the target user's authorized_keys (target-pairing D4)."""
    if os_name == "windows":
        # last field, exactly; both files sshd reads: an administrator's line is in ProgramData (measured
        # 2026-11-07: only the user's file was cleaned and unpair said "removed"). A file is rewritten only when a
        # line goes, in place, so the ProgramData file keeps the ACL sshd insists on.
        ps = ("$c='" + comment + "';$n=0;$r=0;foreach($f in @((Join-Path $env:USERPROFILE '.ssh\\authorized_keys'),"
              "(Join-Path $env:ProgramData 'ssh\\administrators_authorized_keys'))){if(Test-Path $f){"
              "$a=@(Get-Content $f -EA 0);$l=@($a|?{($_ -split ' ')[-1] -ne $c});"
              "if($l.Count -ne $a.Count){[IO.File]::WriteAllLines($f,[string[]]$l);$r+=$a.Count-$l.Count};"
              "$n+=@(Get-Content $f -EA 0|?{($_ -split ' ')[-1] -eq $c}).Count}};'removed '+$r+', left '+$n")
        return f"powershell -NoProfile -EncodedCommand {base64.b64encode(ps.encode('utf-16-le')).decode()}"
    import shlex
    c = shlex.quote(comment)            # the line's LAST field, exactly: not a prefix of another comment
    return (f"f=~/.ssh/authorized_keys; if [ -f $f ]; then awk -v c={c} '$NF != c' $f > $f.desktape && "
            f"cat $f.desktape > $f; rm -f $f.desktape; fi; echo left $(awk -v c={c} '$NF == c {{n++}} END {{print n+0}}' $f 2>/dev/null || echo 0)")


def cmd_unpair(a):
    """target-pairing D4: the target's line first, over the same key; then the key, the profile, known_hosts."""
    key, comment, path = pair_key(a.name), pair_comment(a.name), targets_path()
    cfg = load_targets(path)
    t = cfg["targets"].get(a.name)
    if t is not None and not t.get("paired"):
        raise ValueError(f"unpair: target {a.name!r} was not made by `pair`; it is left as it is")
    remote_ok = a.local_only
    if t is not None and not a.local_only:
        host = ssh_host(t)
        SSH_OPTS[host] = ["-i", key, "-o", "IdentitiesOnly=yes"]
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", *ssh_opts(host), host,
                            remove_line_cmd(t.get("os") or "windows", comment)], capture_output=True, text=True, errors="replace")
        left = re.search(r"left (\d+)", r.stdout)
        remote_ok = r.returncode == 0 and left and left.group(1) == "0"
        gone = re.search(r"removed (\d+)", r.stdout)
        if remote_ok and gone and gone.group(1) == "0":
            print(f"the line '… {comment}' was not on {a.name} (already removed?)")
        elif remote_ok:
            print(f"removed the line '… {comment}' from {a.name}")
        else:
            print(f"could NOT remove it on {a.name} ({(r.stderr or r.stdout).strip()[-200:] or r.returncode}).\n"
                  f"Remove by hand the line ending in ' {comment}' from the user's authorized_keys on {a.name}, "
                  f"then run: desktape.py unpair {a.name} --local-only")
            return 1
    for p in (key, key + ".pub"):
        if os.path.exists(p):
            os.remove(p)
    removed = remove_profile(path, a.name) if t is not None else False
    if t is not None:
        subprocess.run(["ssh-keygen", "-R", t["host"]], capture_output=True)
    print(f"deleted {key}; " + (f"removed target {a.name!r} from {path}" if removed else "no profile to remove") +
          ("; its host key forgotten" if t is not None else ""))
    return 0


KNOWLEDGE = os.path.join(HERE, "knowledge")


def user_knowledge_dir():
    """The user's own knowledge pages (os-knowledge D1), beside the targets file; desktape never writes here."""
    return os.environ.get("DESKTAPE_KNOWLEDGE") or os.path.join(os.path.dirname(targets_path()), "knowledge")


def knowledge_pages(os_name):
    """(base page, the user's pages, the user's page for this OS): base first, then `<os>.md`, then `<os>-*.md`."""
    import glob
    mine = user_knowledge_dir()
    own = os.path.join(mine, f"{os_name}.md")
    pages = ([own] if os.path.exists(own) else []) + sorted(glob.glob(os.path.join(mine, f"{os_name}-*.md")))
    return os.path.join(KNOWLEDGE, f"{os_name}.md"), pages, own


def cmd_knowledge(a):
    """os-knowledge: the base page for the target's OS (published, updated with desktape), then the user's own."""
    os_name = a.for_os
    if not os_name:
        host, _ = choose_target(a.host, a.target) if (a.host or a.target or host_default()) else (None, None)
        os_name = target_os(host) if host and host != "local" else local_os()
    base, pages, own = knowledge_pages(os_name)
    if a.where:
        print(f"base: {base}" + ("" if os.path.exists(base) else " (none for this OS yet)"))
        for p in pages:
            print(f"yours: {p}")
        if own not in pages:
            print(f"yours: {own} (not written yet: put your own notes about {os_name} here)")
        return 0
    if os.path.exists(base):
        print(f"<!-- base: {base} -->\n" + open(base, encoding="utf-8").read().rstrip())
    else:
        print(f"<!-- no base page for {os_name} yet -->")
    for p in pages:
        print(f"\n<!-- yours: {p} -->\n" + open(p, encoding="utf-8").read().rstrip())
    if not pages:
        print(f"\n<!-- yours: none yet; write your own notes to {own} -->")
    return 0


def cmd_tidy(a):
    """scene-tidy: the `tidy` step outside a tape, between takes."""
    with box_lock(a.host, "tidy", queue=queue_wanted(a)) as lk:
        run_dir = new_run_dir("tidy", "adhoc")
        cua = Cua(a.host, os.path.join(run_dir, "audit.jsonl"))
        r = Runner(cua, "test")
        try:
            r.tidy({"keep": a.keep, "minimize": a.minimize, "timeout": a.timeout})
        except OutcomeFailed as e:
            print(f"FAILED: {e}")
            if r.tidied and r.tidied["closed"]:
                print(f"closed before that: {', '.join(r.tidied['closed'])}; minimised: {', '.join(r.tidied['minimised']) or 'nothing'}")
            lk.status(state="ok", step="tidy", error=str(e)[:300])
            return 1
        finally:
            cua.close()
        print(f"closed: {', '.join(r.tidied['closed']) or 'nothing'}\nminimised: {', '.join(r.tidied['minimised']) or 'nothing'}" +
              (f"\nleft as they are: {', '.join(r.tidied['left'])}" if r.tidied["left"] else ""))
        return 0


# ---- chrome-profile: open Chrome in an account's own profile ---------------------------------------------

CHROME_WAIT = 15.0      # seconds for the new window to appear (D3)


def chrome_read(t, rel):
    """A JSON file of the target's Chrome user data folder (`Local State`, `<dir>/Preferences`), or None."""
    if t.mac:
        cmd = 'cat "$HOME/Library/Application Support/Google/Chrome/' + rel + '"'
    else:
        cmd = 'type "%LOCALAPPDATA%\\Google\\Chrome\\User Data\\' + rel.replace("/", "\\") + '"'
    r = t.sh(cmd)
    if r.returncode or not r.stdout.strip():
        logger.warning("chrome: %s not read on %s (exit %s)", rel, t.host, r.returncode)
        return None
    try:
        return json.loads(r.stdout)
    except ValueError as e:
        logger.warning("chrome: %s on %s is not JSON: %s", rel, t.host, e)
        return None


def chrome_profiles(t):
    """chrome-profile D1: [{dir, name, chrome: Chrome sign-in or "", web: [accounts], mapped: [accounts]}]."""
    state = chrome_read(t, "Local State")
    if state is None:
        raise RuntimeError(f"no Chrome profile list on {t.host} (is Chrome installed for this user, and started once?)")
    cache = (state.get("profile") or {}).get("info_cache") or {}
    mapped = TARGET_CHROME.get(t.host, {})
    out = []
    for d, v in sorted(cache.items()):
        prefs = chrome_read(t, f"{d}/Preferences") if CHROME_DIR.fullmatch(d) else None
        web = [a.get("email", "").lower() for a in ((prefs or {}).get("account_info") or []) if a.get("email")]
        out.append({"dir": d, "name": v.get("name") or "", "chrome": (v.get("user_name") or "").lower(), "web": web,
                    "mapped": sorted(a for a, f in mapped.items() if f == d)})
    return out


def chrome_pick(account, profiles, mapped, given=None):
    """chrome-profile D1: (folder, how) — --profile, the targets file's map, the Chrome sign-in, the web sign-in.
    None or several at the deciding step raise ValueError naming the profiles."""
    acct = account.strip().lower()
    if given:
        if not CHROME_DIR.fullmatch(given) or given.strip(" .") != given:
            raise ValueError(f"--profile {given!r} is not a profile folder name (letters, digits, space, _ . -)")
        return given, "--profile"
    if acct in mapped:
        return mapped[acct], "the targets file's chrome_profiles"
    for key, how in (("chrome", "its Chrome sign-in"), ("web", "its web sign-in")):
        hit = [p["dir"] for p in profiles if (acct == p[key] if key == "chrome" else acct in p[key])]
        if len(hit) == 1:
            return hit[0], how
        if len(hit) > 1:
            raise ValueError(f"{account} is signed in {'to Chrome' if key == 'chrome' else 'on the web'} in {len(hit)} "
                             f"profiles ({', '.join(hit)}); say which one in the "
                             f"target's chrome_profiles: {{{account}: <folder>}}, or give --profile")
    raise ValueError(f"no Chrome profile here is signed in to {account}; sign in once in a profile of its own, then "
                     f"add chrome_profiles: {{{account}: <folder>}} to the target, or give --profile")


def chrome_profile_lines(profiles):
    return [f"{p['dir']!r} ({p['name']}): Chrome sign-in {p['chrome'] or '-'}; web {', '.join(p['web']) or '-'}"
            + (f"; mapped: {', '.join(p['mapped'])}" if p["mapped"] else "") for p in profiles]


def chrome_url_check(url, mac, env_names=()):
    """chrome-url-percent: macOS takes any http(s) address without whitespace (it is single-quoted for sh). On Windows
    the line goes through cmd twice, which replaces %NAME% only when NAME is defined (measured): `%` must start a
    percent-encoding, and no text between two signs may name a variable defined on the target."""
    if not url:
        return
    if mac:
        if not re.fullmatch(r"https?://\S+", url):
            raise ValueError(f"--url {url!r}: an http(s) address without whitespace")
        return
    if not re.fullmatch(r"https?://[^\s\"'^&|<>%]*(%[0-9A-Fa-f]{2}[^\s\"'^&|<>%]*)*", url):
        raise ValueError(f"--url {url!r}: on Windows an http(s) address without whitespace, quotes or & | < > ^ "
                         "(cmd reads them), and % only before two hex digits")
    defined = {n.upper() for n in env_names}
    for between in url.split("%")[1:-1]:
        name = between.split(":")[0].upper()
        if name in defined:
            raise ValueError(f"--url {url!r}: cmd would replace %{between}% (the target defines {name})")


def chrome_start_cmd(t, folder, url, env_names=()):
    """chrome-profile D2: the command that starts Chrome in that profile in the desktop session."""
    if not CHROME_DIR.fullmatch(folder):
        raise ValueError(f"profile folder {folder!r} refused")
    chrome_url_check(url, t.mac, env_names)
    if t.mac:
        return ("open -na 'Google Chrome' --args " + shlex_quote(f"--profile-directory={folder}") + " --new-window"
                + (" " + shlex_quote(url) if url else ""))
    tr = f'cmd /c start \\"\\" chrome --profile-directory=\\"{folder}\\" --new-window' + (f" {url}" if url else "")
    return (f'schtasks /create /tn desktape-chrome /tr "{tr}" /sc once /st 23:59 /it{rl_flag(t)} /f >nul '
            f'&& schtasks /run /tn desktape-chrome >nul & schtasks /delete /tn desktape-chrome /f >nul')


def target_env_names(t):
    """chrome-url-percent: the variable names `set` prints on a Windows target (none on macOS)."""
    if t.mac:
        return ()
    r = t.sh("set")
    if r.returncode:
        logger.warning("chrome: `set` on %s failed (%s); a %%NAME%% in --url is not checked", t.host, r.returncode)
        return ()
    return tuple(line.split("=", 1)[0] for line in r.stdout.splitlines() if "=" in line)


def chrome_windows(cua):
    """Chrome's browser windows: on Windows a bubble (translate, save password) is a window of its own without
    " - Google Chrome" in its title (measured), and is never one of them."""
    want = "Google Chrome" if cua.mac else "chrome"
    return [w for w in cua.call("list_windows", {})[0].get("windows", []) if app_is(w, want) and w.get("title")
            and (cua.mac or " - Google Chrome" in w["title"])]


def chrome_new_window(before, after):
    """chrome-profile D3: the new window with the largest area (a translate bubble is a window of its own)."""
    old = {w.get("window_id") for w in before}
    area = lambda x: (x.get("bounds") or {}).get("width", 0) * (x.get("bounds") or {}).get("height", 0)
    return max((w for w in after if w.get("window_id") not in old), key=area, default=None)


def cmd_chrome(a):
    """chrome-profile: a new Chrome window in an account's own profile, in front (the last active Chrome window)."""
    if not a.list and not a.account and not a.profile:
        print("FAILED: give --account EMAIL (or --profile DIR), or --list")
        return 2
    with box_lock(a.host, "chrome", queue=queue_wanted(a)) as lk:
        t = Target(a.host)
        try:
            profiles = chrome_profiles(t)
        except RuntimeError as e:
            print(f"FAILED: {e}")
            return 1
        if a.list:
            print("\n".join(chrome_profile_lines(profiles)) or "no Chrome profile")
            return 0
        try:
            folder, how = chrome_pick(a.account or "", profiles, TARGET_CHROME.get(t.host, {}), a.profile)
            cmd = chrome_start_cmd(t, folder, a.url, target_env_names(t) if a.url and "%" in a.url else ())
        except ValueError as e:
            print(f"FAILED: {e}\nnothing was started; the profiles here:\n  " + "\n  ".join(chrome_profile_lines(profiles)))
            return 1
        if folder not in {p["dir"] for p in profiles}:
            logger.warning("chrome: profile %r is new on %s; Chrome creates it empty", folder, t.host)
        run_dir = new_run_dir("chrome", "adhoc")
        cua = Cua(a.host, os.path.join(run_dir, "audit.jsonl"))
        try:
            lk.status(state="running", step=f"chrome {folder}")
            before = chrome_windows(cua)
            r = t.sh(cmd)
            if r.returncode:
                print(f"FAILED: Chrome did not start on {t.host}: {(r.stderr or r.stdout).strip()[-200:]}")
                return 1
            logger.info("chrome: started profile %r on %s (%s)%s", folder, t.host, how, f", {a.url}" if a.url else "")
            new, end = None, time.time() + CHROME_WAIT
            while new is None and time.time() < end:
                time.sleep(0.8)
                new = chrome_new_window(before, chrome_windows(cua))
            if new is None:
                print(f"FAILED: no new Chrome window within {CHROME_WAIT:g} s after starting profile {folder!r}")
                return 1
            run = Runner(cua, "test")
            app = new.get("app_name") or "chrome"
            if a.only:
                mini = TARGET_TIDY.get(t.host) == "minimize"
                for w in before:
                    if w.get("minimized") or (cua.mac and w.get("is_on_screen") is False):
                        continue
                    if mini:
                        run.minimise_window(app, w, "chrome --only on a tidy: minimize target")
                    else:
                        run.close_program(app, w["pid"], w, ["cmd", "shift", "w"] if cua.mac else ["alt", "f4"],
                                          TIDY_WAIT, True)
                logger.info("chrome --only: %s %d other Chrome window(s)", "minimised" if mini else "closed", len(before))
            run.raise_exact(app, new)
            end = time.time() + 5           # the title is "Untitled" until the page has loaded (measured)
            while time.time() < end and a.url:
                now = next((w for w in chrome_windows(cua) if w.get("window_id") == new["window_id"]), new)
                if now.get("title") != new.get("title"):
                    new = now
                    break
                time.sleep(0.5)
            print(f"opened: profile {folder!r} ({how}); in front: {new.get('title')!r}"
                  + (f"\nother Chrome windows {'minimised' if TARGET_TIDY.get(t.host) == 'minimize' else 'closed'}: {len(before)}"
                     if a.only and before else ""))
            lk.status(state="ok", step=f"chrome {folder}")
            return 0
        except OutcomeFailed as e:
            print(f"FAILED: {e}")
            lk.status(state="ok", step="chrome", error=str(e)[:300])
            return 1
        finally:
            cua.close()


def cmd_grant(a):
    """real-click-policy D3b: answer one macOS system prompt that the target profile's `grants:` names."""
    with box_lock(a.host, f"grant {a.button}", queue=queue_wanted(a)) as lk:
        run_dir = new_run_dir("grant", "adhoc")
        cua = Cua(a.host, os.path.join(run_dir, "audit.jsonl"))
        try:
            if not cua.mac:
                print("FAILED: grant answers a macOS system prompt; this target is not a Mac")
                return 1
            lk.status(state="running", step=f"grant {a.button}")
            try:
                got = mac_grant(cua, a.button, dry_run=a.dry_run)
            except AssertionError as e:
                lk.status(state="failed", step=f"grant {a.button}", error=str(e)[:300])
                print(f"FAILED: {e}\nrun folder: {run_dir}")
                return 1
            lk.status(state="ok", step=f"grant {a.button}")
        finally:
            cua.close()
    print(("dry run, not clicked: " if not got["clicked"] else "clicked: ") +
          f"{got['button']!r} on the {got['owner']!r} prompt at {got['x']},{got['y']} (decision: {got['decision']})")
    return 0


def cmd_lock(a):
    lk = BoxLock(a.host)
    cur, bookings = lk.read(), lk.read_bookings()
    other = lk.blocker(cur, bookings)
    print(f"{a.host}: " + (describe_block(other) if other else
                           ("held by this session, " + describe_lock(cur) if cur and cur.get("holder") == lk.holder
                            else "free")))
    for b in bookings:
        print(f"  booking: {describe_booking(b)}")
    return 0


def cmd_find(a):
    """find-moved-target: the target's address on the local networks, by its pinned host key."""
    if a.forget:
        write_found(a.host, None)
        print(f"{a.host}: found address forgotten; the ssh config's address is used again")
        return 0
    ip, keyname, tried = find_target(a.host)
    if not ip:
        print(f"desktape: {a.host}: no machine with the host key of {keyname} on {', '.join(map(str, lan_networks()))} "
              f"({len(tried)} address(es) with the port open)", file=sys.stderr)
        return 1
    print(f"{a.host}: found at {ip} (host key of {keyname})")
    if a.save:
        write_found(a.host, {"address": ip, "keyname": keyname, "found": round(time.time())})
        print(f"{a.host}: desktape connects to {ip} from now on; `find --forget` goes back to the ssh config")
    return 0


def cmd_book(a):
    """booking-and-panel D3: book the target for this project."""
    lk = BoxLock(a.host)
    made, why = lk.book(parse_at(a.at), parse_duration(a.length), a.note, hold=a.hold)
    if why:
        print(f"desktape: {a.host}: not booked: {why}", file=sys.stderr)
        return 1
    print(f"{a.host}: booked for {lk.label}: {describe_booking(made)}")
    other = lk.held_by(lk.read())
    if other:
        print(f"  note: {a.host} is {describe_block(other)} now; a running command finishes first")
    return 0


def cmd_unbook(a):
    lk = BoxLock(a.host)
    bid = a.id or lk.own_booking_id()[0]
    why = lk.unbook(a.id, force=a.force)
    print(f"{a.host}: " + (why or f"booking {bid} removed"), file=sys.stderr if why else sys.stdout)
    return 1 if why else 0


def cmd_handover(a):
    """booking-handover D1: give this project's booking to another project, with no gap."""
    lk = BoxLock(a.host)
    bid, why = (a.id, None) if a.id else lk.own_booking_id()
    made, why = (None, why) if why else lk.handover(bid, a.to, force=a.force)
    if why:
        print(f"desktape: {a.host}: not handed over: {why}", file=sys.stderr)
        return 1
    print(f"{a.host}: handed over to {a.to}: {describe_booking(made)}")
    return 0


def known_hosts(cfg):
    """[(name, host, profile)] of the targets file, plus hosts that only have lock or booking files."""
    rows, seen = [], set()
    for name, t in sorted(cfg["targets"].items()):
        rows.append((name, ssh_host(t), t)); seen.add(re.sub(r"[^\w.@-]+", "_", ssh_host(t)))
    for f in sorted(glob.glob(os.path.join(lock_dir(), "*.json"))):
        stem = os.path.basename(f)[:-len(".json")]
        stem = stem[:-len(".bookings")] if stem.endswith(".bookings") else stem
        if stem not in seen:
            rows.append((stem, stem, {})); seen.add(stem)
    return rows


def cmd_bookings(a):
    """Every target's bookings (booking-and-panel D3)."""
    n = 0
    now = time.time()
    for name, host, _ in known_hosts(load_targets()):
        for b in BoxLock(host).read_bookings():
            extra = ""
            if b["from"] <= now < b["until"]:          # booking-handover D2, D3
                idle = booking_idle(b, now)
                extra += f" | unused for {idle // 60:.0f} min" + (" (yields to others)" if idle >= BOOK_IDLE else "")
                waits = booking_waiters(b, now)
                if waits:
                    extra += " | waiting: " + ", ".join(f"{k} since {when(v['since'], now)}" for k, v in waits.items())
            print(f"{name} [{host}]: {describe_booking(b)}{extra}"); n += 1
    if not n:
        print("no bookings")
    return 0


def status_line(host, cur, now=None):
    """One line for a watcher (step-effect-check D5)."""
    if not cur:
        return f"{host}: free"
    now = now or time.time()
    age = lambda t: f"{now - t:.0f} s ago" if t else "never"
    line = (f"{host}: {cur.get('label') or cur.get('holder')} {cur.get('state') or 'idle'}"
            f" | step: {cur.get('step') or cur.get('command')} | last ok {age(cur.get('last_ok_at'))}"
            f" | strikes {cur.get('strikes') or 0}/{STRIKES} | updated {age(cur.get('updated'))}")
    if cur.get("error") and cur.get("state") != "ok":
        line += f" | error: {cur['error'][:160]}"
    if cur.get("stuck"):
        line += f" | report: {cur['stuck']}"
    return line


def cmd_status(a):
    cur = BoxLock(a.host).read()
    print(json.dumps(cur, ensure_ascii=False, indent=2) if a.json else status_line(a.host, cur))
    return 0


# claude-plugin D1: the one command per OS that installs each piece; doctor prints them, it never runs them (D2)
INSTALL = {
    "uv": {"win32": "winget install --id astral-sh.uv -e", "darwin": "brew install uv",
           "linux": "curl -LsSf -o uv-install.sh https://astral.sh/uv/install.sh, read it, then sh uv-install.sh "
                    "(or your distribution's uv package)"},
    "pyyaml": {"any": "uv run desktape.py …  (uv brings PyYAML; without uv: python -m pip install --user pyyaml)"},
    "ssh": {"win32": "Settings › System › Optional features › OpenSSH Client", "darwin": "(built in)",
            "linux": "sudo apt install openssh-client  (or your distribution's package)"},
    "driver": {"win32": "the pinned Cua Driver install, in the desktop session, not over SSH: docs/windows-setup.md §2",
               "darwin": "bash macos/cua-setup.sh  (docs/macos-setup.md step 2)"},
    "daemon": {"darwin": "open -n -g -a CuaDriver --args serve"},
    "grants": {"darwin": "~/.local/bin/cua-driver permissions grant, by a person at the Mac (docs/macos-setup.md step 3)"},
    "swiftc": {"darwin": "xcode-select --install"},
    "ffmpeg": {"win32": "winget install --id Gyan.FFmpeg -e", "darwin": "brew install ffmpeg-full",
               "linux": "sudo apt install ffmpeg"},
}
MAC_APP = "/Applications/CuaDriver.app"


def mac_permissions(driver=MAC_DRIVER):
    """The daemon's own answer about its grants (`cua-driver permissions status --json`), or {} when it gives none."""
    try:
        r = subprocess.run([os.path.expanduser(driver), "permissions", "status", "--json"], capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=20)
        return json.loads(r.stdout[r.stdout.index("{"):]) if "{" in r.stdout else {}
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        logger.warning("cua-driver permissions status did not answer: %s", e)
        return {}


def mac_app_version(app=MAC_APP):
    import plistlib
    try:
        return plistlib.load(open(os.path.join(app, "Contents", "Info.plist"), "rb")).get("CFBundleShortVersionString")
    except (OSError, ValueError) as e:
        logger.debug("no version of %s: %s", app, e)
        return None


def doctor_mac(rows, video, which, exists, how, perms, version):
    """macos-target: the driver app, its daemon, its grants, the OCR compiler and, for video, ffmpeg-full."""
    v = version() if exists(MAC_APP) else None
    rows.append((v == DRIVER_VERSION and exists(os.path.expanduser(MAC_DRIVER)), f"Cua Driver {DRIVER_VERSION}",
                 f"{MAC_APP} {v}" if v == DRIVER_VERSION else
                 (f"{MAC_APP} is {v}, not {DRIVER_VERSION}: " if v else "") + how("driver")))
    p = perms() if v else {}
    running = bool(p.get("daemon_running", "accessibility" in p))
    rows.append((running, "driver daemon", "running" if running else how("daemon")))
    if running:
        for key, piece in (("accessibility", "Accessibility"), ("screen_recording", "Screen Recording")):
            ok = p.get(key) is True
            rows.append((ok, f"{piece} for CuaDriver", "granted" if ok else
                         ("not known yet: " if p.get("status") == "unknown" else "not granted: ") + how("grants")))
    rows.append((bool(which("swiftc")), "swiftc (OCR)", "found" if which("swiftc") else how("swiftc")))
    rows.append((exists(FFMPEG_MAC), "ffmpeg-full", "found" if exists(FFMPEG_MAC) else how("ffmpeg")))   # required


def doctor_report(local=False, video=False, which=shutil.which, exists=os.path.exists, platform=sys.platform,
                  perms=mac_permissions, version=mac_app_version):
    """[(ok, piece, detail)] for what this machine needs (claude-plugin): the controller always; a Windows or
    macOS target on this machine with `local`; recording with `video`."""
    osname = "win32" if platform.startswith("win") else "darwin" if platform == "darwin" else "linux"
    how = lambda piece: INSTALL[piece].get(osname) or INSTALL[piece].get("any") or "see docs/install.md"
    rows = [(sys.version_info >= (3, 9), "Python 3.9+", f"{sys.version.split()[0]}" if sys.version_info >= (3, 9)
             else how("uv")), (True, "PyYAML", yaml.__version__)]
    # uv's own installers put it in ~/.local/bin (or ~/.cargo/bin), which a running shell may not have on its
    # PATH yet (measured: Claude Code's shell on Windows); found there, it is installed, not missing
    home = [os.path.join(os.path.expanduser("~"), d, "uv" + (".exe" if osname == "win32" else ""))
            for d in (".local/bin", ".cargo/bin")]
    if osname == "win32":       # install-cold-read: `winget install astral-sh.uv` links it here, new shells only
        home.append(os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WinGet", "Links", "uv.exe"))
    off_path = next((p for p in home if exists(p)), None)
    rows.append((bool(which("uv") or off_path), "uv", "found" if which("uv") else
                 f"{off_path} (not on this shell's PATH: call it by that path, or open a new terminal)" if off_path
                 else how("uv")))
    if local:
        if osname == "darwin":
            doctor_mac(rows, video, which, exists, how, perms, version)
        elif osname != "win32":
            rows.append((False, "Windows or macOS",
                         "--local drives the driver on this machine, which must be Windows or macOS; this machine "
                         "can drive another one: run `desktape doctor` without --local, then `desktape doctor --target "
                         "NAME` for the Windows or macOS machine"))
        else:
            exe = os.path.expandvars(EXE)
            others = sorted(os.path.basename(os.path.dirname(p)).split("-")[0] for p in glob.glob(
                os.path.join(os.path.dirname(os.path.dirname(exe)), "*", "cua-driver.exe")) if p != exe and exists(p))
            rows.append((exists(exe), f"Cua Driver {DRIVER_VERSION}", exe if exists(exe) else
                         (f"found {', '.join(others)}, not {DRIVER_VERSION}: " if others else "") + how("driver")))
            ff = find_ffmpeg_win(exists, which, glob_=lambda pattern: [p for p in glob.glob(pattern) if exists(p)])
            rows.append((bool(ff), "ffmpeg", ff or how("ffmpeg")))          # required: the driver records through it
    else:
        rows.append((bool(which("ssh")), "ssh client", "found" if which("ssh") else how("ssh")))
    return rows


def doctor_browsers(host, cua=None):
    """chrome-page-text: a row for each Chrome or Edge window on the target whose page has no UI Automation tree on
    two reads. Nothing when the driver does not answer (doctor's other rows say why) or no browser is open."""
    run_dir = None
    try:
        if cua is None:
            run_dir = new_run_dir("doctor", "adhoc")
            cua = Cua(host, os.path.join(run_dir, "audit.jsonl"))
        rows = []
        for w in cua.call("list_windows", {})[0].get("windows", []):
            app, title = w.get("app_name") or w.get("app") or "", w.get("title") or ""
            if not title or not browser_window(app, title) or not w.get("is_on_screen", True):
                continue
            r = Runner(cua, "test")
            r.win, r.title, r.app = {"pid": w["pid"], "window_id": w["window_id"]}, title, app
            r.snapshot()
            read_page_again(r)
            if not has_page(r.tree):
                rows.append((False, f"page tree of {title!r}", "the browser gives no page to UI Automation: "
                             + BROWSER_HIDDEN_HINT))
        return rows
    except Exception as e:
        logger.warning("doctor: the browser windows on %s were not checked: %s", host, e)
        return []
    finally:
        if run_dir and cua is not None:
            cua.close()


def driver_hint(mac):
    """install-cold-read: what to do when a target's driver does not answer."""
    return ("Next: `desktape pair NAME --check`; to install it: " + ("docs/macos-setup.md step 2, its permissions step 3"
            if mac else "docs/windows-setup.md §2, in the desktop session") + " (on that machine)")


def doctor_target_driver(host, mac=False, cua=None):
    """install-cold-read: a named target's driver answers (its window list), then the browser rows; a row that is
    not ok when it does not, so `doctor --target` never says everything is in place without the driver."""
    run_dir = None
    try:
        if cua is None:
            run_dir = new_run_dir("doctor", "adhoc")
            cua = Cua(host, os.path.join(run_dir, "audit.jsonl"))
        n = len(cua.call("list_windows", {})[0].get("windows", []))
        said = f"answers ({n} windows)"
        v = getattr(cua, "version", None)
        if v:       # driver-054 1.4: the version found, and whether it is this target's pin
            found, pin = ".".join(map(str, v)), driver_pin(host)
            said += f", version {found}" + ("" if found == pin else
                                             f", not the pinned {pin}: " + driver_hint(mac).replace("Next: ", "", 1))
        return [(True, f"Cua Driver on {host}", said)] + doctor_browsers(host, cua)
    except (Exception, SystemExit) as e:
        logger.warning("doctor: the driver on %s did not answer: %s", host, e)
        return [(False, f"Cua Driver on {host}", f"did not answer: {str(e)[:200]}. " + driver_hint(mac))]
    finally:
        if run_dir and cua is not None:
            cua.close()


def doctor_verdict(missing, target_checked):
    """install-cold-read: the last line never says more than was checked, and names the next command."""
    if missing:
        return f"{len(missing)} missing: install each with the command shown, then run doctor again"
    if target_checked:
        return "everything is in place"
    return ("this computer is ready to drive; no target was checked. Next: `desktape doctor --target NAME` for a "
            "machine you have paired, or `desktape pair NAME --os windows` (or --os macos) to set up a new one; "
            "`desktape doctor --local` when the program runs on this Windows or macOS computer")


def cmd_doctor(a):
    rows = doctor_report(a.local, a.video)
    if not a.local and (a.host or a.target or host_default()):     # a named target: what it needs, over SSH
        host, t = None, None
        try:
            host, _ = choose_target(a.host, a.target)
            t = Target(host)
            ff = t.ffmpeg()
            rows.append((bool(ff), f"ffmpeg on {host}", ff or INSTALL["ffmpeg"]["darwin" if t.mac else "win32"]
                         + " (run it on that machine)"))
        except (Exception, SystemExit) as e:
            note = found_note(host) if host else ""     # found-address-fallback D3: the likely cause, named
            rows.append((False, f"target {host or a.host or a.target}", f"not reachable: {e}. " +
                         (f"Likely cause: {note}. " if note else "") + "Next: `desktape "
                         "targets` lists the known names; `desktape pair NAME --check` tests the key login; a new "
                         "machine: `desktape pair NAME --os windows` (docs/pairing.md)"))
        else:
            if found_note(host):
                rows.append((True, f"address of {host}", found_note(host)))
        if host:
            rows += doctor_target_driver(host, mac=bool(t and t.mac))
    for ok, piece, detail in rows:
        print(f"{'ok     ' if ok else 'MISSING'}  {piece}: {detail}")
    missing = [p for ok, p, _ in rows if not ok]
    target_checked = a.local or any(p.startswith(("ffmpeg on ", "target ", "Cua Driver on ")) for _, p, _ in rows)
    print(doctor_verdict(missing, target_checked))
    logger.info("doctor: %d checked, %d missing%s", len(rows), len(missing), f" ({', '.join(missing)})" if missing else "")
    return 0 if not missing else 1


def cmd_targets(a):
    """Every named target with its label, host, note, lock and status (target-profiles)."""
    cfg = load_targets()
    try:
        chosen, _ = choose_target(a.host, a.target, dict(os.environ), cfg)
    except ValueError as e:
        chosen = None
        print(f"# {e}")
    print(f"# targets: {cfg['path']}" + ("" if cfg["targets"] else " (no file, or no targets in it)"))
    rows = [(n, ssh_host(t), t) for n, t in sorted(cfg["targets"].items())]
    if chosen and chosen not in {h for _, h, _ in rows}:
        rows.append(("(ad hoc)", chosen, {}))
    for name, host, t in rows:
        mark = "*" if host == chosen else " "
        default = " (default)" if name == cfg["default"] else ""
        print(f"{mark} {name}{default}: {t.get('label') or ''} [{host}]".replace(":  [", ": ["))
        if t.get("note"):
            print(f"    note: {t['note']}")
        lk = BoxLock(host)
        print("    " + status_line(host, lk.read()))
        for b in lk.read_bookings():
            print(f"    booking: {describe_booking(b)}")
    return 0


def cmd_unlock(a):
    why = BoxLock(a.host).unlock()
    print(f"{a.host}: " + (why or "given back"))
    return 0 if why in (None, "not held") else 1


# ---- the panel (booking-and-panel D5, D6) -------------------------------------------------------

PANEL_PORT = 8645
PANEL_HTML = os.path.join(HERE, "panel", "panel.html")
FRAME_IDLE = 10.0             # D6: a grabber stops this long after the last frame request
FRAME_RETRY = 5.0             # and waits this long after a failed frame
REVIVE_EVERY = 180.0          # panel-live D7: a vanished driver daemon is started again at most this often
FPS_RANGE, SIZE_RANGE = (0.2, 15.0), (320, 1920)
DRIVER_FPS_MAX = 5.0           # panel-live D4: a driver frame costs 150 ms to 1 s; more than this is the stream's job
ASK_WINDOW = 3.0               # seconds a viewer's ask for a rate and size counts (see FrameGrabber.want)
DRIVER_IDLE_MAX = 3.0          # panel-bandwidth D2: driver frames of an unchanged screen come at most this far apart
DRIVER_SAME_ROWS = 0.03        # D2: a frame whose changed rows are at most this share counts as unchanged (a menu-bar clock)
STREAM_START, STREAM_STALL = 10.0, 5.0   # seconds to the first streamed frame; a stream silent this long is dead
STREAM_TASK = 30.0             # seconds for the capture task to be made over SSH (12 s measured on a slow PC)
WIN_HELPERS = {}               # host -> the compiled input helper's path there, for this panel run
STREAM_SCRIPT_PUT = set()      # hosts that have this panel run's live-stream.ps1
WIN_INPUT_SRC = os.path.join(HERE, "windows", "desktape-input.cs")
CSC = r"%WINDIR%\Microsoft.NET\Framework64\v4.0.30319\csc.exe"   # the .NET Framework's compiler, on every Windows 10/11
WIN_VK = {"return": 0x0D, "tab": 0x09, "escape": 0x1B, "backspace": 0x08, "delete": 0x2E, "up": 0x26, "down": 0x28,
          "left": 0x25, "right": 0x27, "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22, "space": 0x20,
          "ctrl": 0x11, "alt": 0x12, "shift": 0x10, "win": 0x5B, "cmd": 0x5B,
          **{f"f{i}": 0x6F + i for i in range(1, 13)}, **{c: ord(c.upper()) for c in "abcdefghijklmnopqrstuvwxyz0123456789"}}
STREAM_RETRY = 60.0            # after a failed stream, driver frames for this long
STREAM_PORTS = (48650, 48999)  # the target's loopback port is drawn from these, per stream
LIVE_PS1 = os.path.join(HERE, "windows", "live-stream.ps1")
FFMPEG_RELAY = set()           # panel-bandwidth D4: hosts whose sshd refuses `ssh -W`; their relay is ffmpeg there
FORWARD_REFUSED = ("administratively prohibited", "forwarding disabled", "open failed: unknown channel type")
STREAM_DECODE = ("-hide_banner -loglevel error -flags low_delay -probesize 32 -analyzeduration 0 "
                 "-threads 1 -f nut -i pipe:0 -fps_mode passthrough -pix_fmt yuvj420p -c:v mjpeg -q:v 4 -flush_packets 1 -f mjpeg "
                 "pipe:1")
CONTROL_IDLE = 120.0          # panel-control D2: control gives the lock back after this long without input
CONTROL_KEYS = {"return", "tab", "escape", "backspace", "delete", "up", "down", "left", "right", "home", "end",
                "pageup", "pagedown", "space", *(f"f{i}" for i in range(1, 13))}
CONTROL_MODS = {"ctrl", "alt", "shift", "win", "cmd"}
REACH_EVERY = 30.0            # D5: how often the SSH endpoints are probed
PANEL_AUDIT_DAYS = 7
LOOPBACK = {"127.0.0.1", "localhost", "::1"}


INPUT_SESSIONS = [0]          # panel-live D1: a counter for the input sessions' labels
FIND_EVERY = 600.0            # find-moved-target D3: the panel looks for an unreachable target at most this often
FIND_PORT_TIMEOUT = 0.5       # D1: seconds a sweep waits for one address's port
_FOUND = {"mtime": None, "data": {}}


def found_path(directory=None):
    """Beside the locks folder, not in it: every JSON file there is a target's lock (the panel lists them)."""
    return os.path.join(os.path.dirname(directory or lock_dir()), "found.json")


def found_addresses(directory=None):
    """find-moved-target D2: {host: {"address", "keyname", "found"}}, re-read when the file changes."""
    p = found_path(directory)
    try:
        m = os.path.getmtime(p)
    except OSError:
        return {}
    if _FOUND.get("path") != p or _FOUND["mtime"] != m:
        try:
            _FOUND.update(path=p, mtime=m, data=json.load(open(p, encoding="utf-8")) or {})
        except (OSError, ValueError) as e:
            logger.warning("found addresses not read (%s): %s", p, e)
            return {}
    return _FOUND["data"]


def ssh_opts(host, check=True):
    """The SSH options for a host: its profile's identity file, and a found address over the configured one (D2).
    The key is still checked under its own name, so a found address never weakens the host key check.
    found-address-fallback D1: a found address that does not answer gives way to the configured one first."""
    o = list(SSH_OPTS.get(host, []))
    f = found_addresses().get(host)
    if f and f.get("address") and check and drop_stale_found(host, f):
        f = None
    if f and f.get("address"):
        o += ["-o", f"HostName={f['address']}", "-o", f"HostKeyAlias={f['keyname']}"]
    return o


_FOUND_CHECKED = {}           # found-address-fallback D1: (host, address) -> when it was last checked, this process


def drop_stale_found(host, f, tcp=None, config=None, scan=None, known=None, forget=None, now=None):
    """found-address-fallback D1: True when the found address `f` was forgotten because it does not answer and the
    ssh config's own address shows the same pinned host key. Checked once per (host, address) per FIND_EVERY."""
    now = time.time() if now is None else now
    k = (host, f.get("address"))
    if now - _FOUND_CHECKED.get(k, -FIND_EVERY) < FIND_EVERY:
        return False
    _FOUND_CHECKED[k] = now
    tcp, config, scan = tcp or probe_tcp, config or ssh_config, scan or scan_keys
    known, forget = known or pinned_keys, forget or write_found
    try:
        kv = config(host)
        if kv.get("proxyjump", "none") != "none" or kv.get("proxycommand", "none") != "none":
            return False
        port, configured = int(kv.get("port") or 22), kv.get("hostname") or host.split("@")[-1]
        if configured == f["address"]:
            return False
        res = tcp((f["address"], port), 2.0, {})
        if res.get("ok"):
            return False
        same = scan(configured, port) & known(f["keyname"], port)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        logger.warning("%s: the found address %s was not checked: %s", host, f.get("address"), e)
        return False
    if same:            # D2: say it, both ways
        forget(host, None)
        logger.warning("%s: the found address %s does not answer (%s); the ssh config's %s shows the same host key, "
                       "so desktape connects there again (found address forgotten)", host, f["address"],
                       res.get("detail"), configured)
        return True
    logger.warning("%s: desktape connects to the found address %s (from `find --save`), not the ssh config's %s, and "
                   "it does not answer (%s); `desktape find --forget` goes back to the ssh config", host, f["address"],
                   configured, res.get("detail"))
    return False


def found_note(host):
    """found-address-fallback D3: a found address in use for this host, in one phrase, or ''."""
    f = found_addresses().get(host)
    if not (f and f.get("address")):
        return ""
    return (f"desktape connects to {f['address']}, found by `find --save`, not the ssh config's address; "
            "`desktape find --forget` goes back to it")


def write_found(host, entry, directory=None):
    """Save (entry a dict) or forget (entry None) a host's found address."""
    p = found_path(directory)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    data = dict(found_addresses(directory))
    old = data.get(host)
    if entry is None:
        data.pop(host, None)
    else:
        data[host] = entry
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, p)
    _FOUND.update(path=p, mtime=os.path.getmtime(p), data=data)     # a write within one clock tick keeps its mtime
    logger.info("found address of %s: %s -> %s", host, (old or {}).get("address"), (entry or {}).get("address"))


def ssh_config(host):
    """`ssh -G` for a host as configured (no found address), as a dict."""
    r = subprocess.run(["ssh", "-G", *SSH_OPTS.get(host, []), host], capture_output=True, text=True, timeout=5)
    return dict(l.split(" ", 1) for l in r.stdout.splitlines() if " " in l)


def pinned_keys(keyname, port):
    """{(type, key)} known_hosts holds for a name (and `[name]:port`), hashed or not."""
    keys = set()
    for name in [keyname] + ([f"[{keyname}]:{port}"] if port != 22 else []):
        r = subprocess.run(["ssh-keygen", "-F", name], capture_output=True, text=True)
        keys |= {tuple(l.split()[1:3]) for l in r.stdout.splitlines() if l and not l.startswith("#") and len(l.split()) >= 3}
    return keys


def scan_keys(ip, port):
    r = subprocess.run(["ssh-keyscan", "-T", "3", "-p", str(port), ip], capture_output=True, text=True, timeout=20)
    return {tuple(l.split()[1:3]) for l in r.stdout.splitlines() if l and not l.startswith("#") and len(l.split()) >= 3}


def lan_networks():
    """The controller's private IPv4 networks to search, a /24 around each address; VPN ranges left out (D1)."""
    nets = []
    for ip in lan_addresses(vpn=False):
        n = ipaddress.ip_network(f"{ip}/24", strict=False)
        if n not in nets:
            nets.append(n)
    return nets


def sweep_port(nets, port, timeout=FIND_PORT_TIMEOUT):
    """The addresses on these networks whose port accepts a TCP connection, in address order."""
    import socket
    from concurrent.futures import ThreadPoolExecutor
    def accepts(a):
        try:
            socket.create_connection((str(a), port), timeout=timeout).close()
            return str(a)
        except OSError:
            return None
    with ThreadPoolExecutor(64) as ex:
        found = [a for a in ex.map(accepts, [h for n in nets for h in n.hosts()]) if a]
    return found


def find_target(host, nets=None, sweep=sweep_port, scan=scan_keys, known=pinned_keys, config=ssh_config):
    """find-moved-target D1: (address or None, key name, addresses tried). The target is the machine on the
    controller's private networks that shows the host key pinned for it; nothing logs in."""
    kv = config(host)
    if kv.get("proxyjump", "none") != "none" or kv.get("proxycommand", "none") != "none":
        raise ValueError(f"{host} is reached through a proxy; it cannot be found on the local network")
    port = int(kv.get("port") or 22)
    alias = kv.get("hostkeyalias", "none")
    keyname = alias if alias and alias != "none" else kv.get("hostname") or host.split("@")[-1]
    pinned = known(keyname, port)
    if not pinned:
        raise ValueError(f"no host key pinned for {keyname} in known_hosts; connect once with ssh to pin it")
    nets = lan_networks() if nets is None else nets
    tried = sweep(nets, port)
    logger.info("find %s: port %d open on %d address(es) of %s", host, port, len(tried), ", ".join(map(str, nets)))
    configured = kv.get("hostname")         # one machine on two addresses: the configured one first (D1)
    for ip in sorted(tried, key=lambda a: a != configured):
        try:
            if scan(ip, port) & pinned:
                return ip, keyname, tried
        except (OSError, subprocess.TimeoutExpired) as e:
            logger.debug("find %s: no key from %s (%s)", host, ip, e)
    return None, keyname, tried


def ssh_endpoint(host):
    """(hostname, port) that ssh connects to for this destination (`ssh -G`, so ~/.ssh/config aliases count);
    None for `local` or a destination behind a proxy, where a TCP probe says nothing."""
    if host == "local":
        return None
    try:
        r = subprocess.run(["ssh", "-G", *ssh_opts(host), host], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.warning("ssh -G %s failed (%s); probing the name as written", host, e)
        return host.split("@")[-1], 22
    kv = dict(l.split(" ", 1) for l in r.stdout.splitlines() if " " in l)
    if kv.get("proxyjump", "none") != "none" or kv.get("proxycommand", "none") != "none":
        return None
    return kv.get("hostname") or host.split("@")[-1], int(kv.get("port") or 22)


def net_kind(ip):
    """panel-address: which network an address is on: lan, vpn (100.64/10, Tailscale's), loopback or public."""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return None
    if a.is_loopback:
        return "loopback"
    if a.version == 4 and a in ipaddress.ip_network(VPN_NET) or a.version == 6 and a in ipaddress.ip_network("fd7a:115c:a1e0::/48"):
        return "vpn"            # Tailscale's IPv4 range, and its IPv6 one
    return "lan" if a.is_private or a.is_link_local else "public"


def probe(host, timeout=2.0):
    """{"ok": bool or None, "checked": t, "detail": …}: does the target's SSH port accept a connection? With
    panel-address, also the `address` and `port` it tried and the `net` that address is on."""
    import socket
    ep = ssh_endpoint(host)
    if not ep:
        return {"ok": None, "checked": time.time(), "detail": "local" if host == "local" else "behind a proxy"}
    where = {}
    res = probe_tcp(ep, timeout, where)
    if where.get("address"):
        res.update(address=where["address"], port=ep[1], net=net_kind(where["address"]))
    return res


def probe_tcp(ep, timeout, where):
    import socket
    t0 = time.time()
    try:
        try:
            socket.getaddrinfo(ep[0], ep[1])
        except socket.gaierror:
            # a Python with its own libc (Homebrew on Linux) lacks the system's mDNS module: ask the system resolver
            r = subprocess.run(["getent", "ahostsv4", ep[0]], capture_output=True, text=True, timeout=5) \
                if shutil.which("getent") else None
            if not (r and r.stdout.split()):
                raise
            logger.debug("%s resolved by getent: %s", ep[0], r.stdout.split()[0])
            ep = (r.stdout.split()[0], ep[1])
        try:
            where["address"] = socket.getaddrinfo(ep[0], ep[1], type=socket.SOCK_STREAM)[0][4][0]
        except (OSError, IndexError) as e:
            logger.debug("no address for %s: %s", ep[0], e)
        c = socket.create_connection(ep, timeout=timeout)
        where["address"] = c.getpeername()[0]       # the one actually connected to
        try:              # find-moved-target D4: a port forward accepts even when the machine behind it is silent
            c.settimeout(max(timeout, 3.0))
            greeting = c.recv(64)
        except OSError:
            greeting = b""
        finally:
            c.close()
        if not greeting.startswith(b"SSH-"):
            return {"ok": False, "checked": t0, "detail": "accepts connections, no SSH greeting"}
        return {"ok": True, "checked": t0, "detail": f"ssh answered in {int((time.time() - t0) * 1000)} ms"}
    except OSError as e:
        return {"ok": False, "checked": t0, "detail": f"ssh: {e.strerror or e}"}


def read_activity(directory=None, last=400):
    path = os.path.join(directory or lock_dir(), "activity.jsonl")
    try:
        lines = open(path, encoding="utf-8").readlines()[-last:]
    except FileNotFoundError:
        return []
    out = []
    for l in lines:
        try:
            out.append(json.loads(l))
        except ValueError:
            logger.warning("skipping a broken line in %s", path)
    return out


def close_quietly(cua, host):
    """Close a driver connection and reap its ssh process, so an idle panel leaves no zombie behind."""
    try:
        cua.close()
        if getattr(cua, "p", None) is not None:
            cua.p.wait(timeout=5)
    except Exception as e:
        logger.warning("panel: closing the driver connection to %s: %s", host, e)


def split_jpegs(buf):
    """panel-live D3: (whole JPEG frames, the unfinished rest) from an MJPEG byte stream. FFD9 cannot occur inside a
    frame's coded data (a coded FF is followed by 00), so a frame runs from FFD8 to the next FFD9."""
    frames = []
    while True:
        i = buf.find(b"\xff\xd8")
        if i < 0:
            return frames, b""
        j = buf.find(b"\xff\xd9", i + 2)
        if j < 0:
            return frames, buf[i:]
        frames.append(buf[i:j + 2]); buf = buf[j + 2:]


def stream_fps(fps):
    """panel-bandwidth D1: the stream's whole-number rate for an asked one: rounded, 1 to 15."""
    return int(min(max(round(float(fps)), 1), 15))


def png_rows(data):
    """panel-bandwidth D2: a PNG's filtered scanlines (zlib only, no image library), or None for anything else.
    A changed pixel changes its own row (or the row's filter); comparing rows needs no full decode."""
    import struct, zlib
    if not data or data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    try:
        i, idat, ihdr = 8, [], None
        while i + 8 <= len(data):
            n, kind = struct.unpack(">I4s", data[i:i + 8])
            if kind == b"IHDR":
                ihdr = struct.unpack(">IIBBBBB", data[i + 8:i + 21])
            elif kind == b"IDAT":
                idat.append(data[i + 8:i + 8 + n])
            elif kind == b"IEND":
                break
            i += 12 + n
        w, h, depth, color, _, _, interlace = ihdr
        if interlace:
            return None
        stride = 1 + (w * {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color] * depth + 7) // 8
        raw = zlib.decompress(b"".join(idat))
        return [raw[k:k + stride] for k in range(0, stride * h, stride)]
    except (TypeError, KeyError, ValueError, struct.error, zlib.error) as e:
        logger.debug("panel: frame rows not read (%s)", e)
        return None


def frame_same(old_rows, new_rows):
    """D2: True when at most DRIVER_SAME_ROWS of the rows differ (a ticking clock, a blinking caret)."""
    if not old_rows or not new_rows or len(old_rows) != len(new_rows):
        return False
    return sum(a != b for a, b in zip(old_rows, new_rows)) <= DRIVER_SAME_ROWS * len(new_rows)


def driver_gap(fps, unchanged):
    """panel-bandwidth D2: seconds to the next driver frame, doubled for each identical frame in a row, capped."""
    gap = 1.0 / min(fps, DRIVER_FPS_MAX)
    return min(gap * 2 ** min(unchanged, 8), max(gap, DRIVER_IDLE_MAX))


class LiveStream:
    """panel-live D3: a Windows target's screen as MJPEG. ffmpeg runs in the person's desktop session (an SSH session
    cannot capture), serves one viewer on the loopback, and ends with it; an SSH relay brings the frames here."""

    def __init__(self, host, fps, width, on_frame, start=True, codec="mjpeg"):
        self.host, self.fps, self.width, self.on_frame = host, int(fps), int(width), on_frame
        self.codec = codec          # D8: "h264" on the wire, decoded here into JPEG frames; "mjpeg" as before
        self.dec = None
        self.t0, self.last, self.frames, self.p, self.why, self.failed = time.time(), 0.0, 0, None, None, False
        self.port, self.started, self.stopped = None, False, threading.Event()
        if start:            # the task and the relay start off the grabber's thread: driver frames go on meanwhile
            threading.Thread(target=self._run, daemon=True, name=f"stream-{host}").start()

    def _run(self):
        try:
            self._start()
        except Exception as e:
            self.why, self.failed = str(e)[:200], True
            return
        self.t0, self.started = time.time(), True     # the first frame's deadline counts from a running capture
        self._read()

    def _start(self):
        t = Target(self.host)
        ff = t.ffmpeg()
        if not ff:
            raise RuntimeError(f"no ffmpeg on {self.host}")
        self.port = random.SystemRandom().randint(*STREAM_PORTS)
        if self.host not in STREAM_SCRIPT_PUT:          # each SSH round trip to a slow PC costs seconds (measured)
            end_captures(t)                             # D4: an earlier panel run's capture blocks new ones
            t.mkdir("desktape")
            t.put(LIVE_PS1, "desktape/live-stream.ps1")
            STREAM_SCRIPT_PUT.add(self.host)
        tn = f"desktape-live-{self.port}"
        tr = (HIDDEN + "powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "
              f"\\\"%USERPROFILE%\\desktape\\live-stream.ps1\\\" -Port {self.port} -Fps {self.fps} -Width {self.width}"
              f" -Codec {self.codec}")
        r = t.sh(f'schtasks /create /tn {tn} /tr "{tr}" /sc once /st 23:59 /it{rl_flag(t)} /f >nul '
                 f'&& schtasks /run /tn {tn} >nul & schtasks /delete /tn {tn} /f >nul')
        if r.returncode:
            raise RuntimeError(f"the stream task did not start on {self.host}: {(r.stderr or r.stdout).strip()[-200:]}")
        # panel-bandwidth D4: sshd's own forward to the loopback port (`-W`), no process there; ffmpeg as before
        # where the sshd refuses forwarding. H.264 goes in NUT, which frames each packet with its size.
        wire = "nut" if self.codec == "h264" else "mjpeg"
        if self.host in FFMPEG_RELAY:
            nobuf = "" if self.codec == "h264" else "-fflags nobuffer "   # it drops the probed packets: H.264's first keyframe (measured)
            self.relay = [*("ssh -o BatchMode=yes".split()), *t.opts, self.host,
                          f'"{ff}" -hide_banner -loglevel error {nobuf}-flags low_delay -probesize 32 -analyzeduration 0 '
                          f'-f {wire} -i tcp://127.0.0.1:{self.port} -c copy -flush_packets 1 -f {wire} -']
        else:
            self.relay = [*("ssh -o BatchMode=yes".split()), *t.opts, "-W", f"127.0.0.1:{self.port}", self.host]
        logger.info("panel: live stream of %s starting (port %d on its loopback, %d fps, %d px, %s)",
                    self.host, self.port, self.fps, self.width, self.codec)

    def _read(self):
        deadline = time.time() + STREAM_START   # the listener may not be up yet: the relay is refused and ends at once
        while time.time() < deadline:            # (an `ssh -W` in a fraction of a second: retried until the deadline)
            if self.stopped.is_set():
                return
            time.sleep(0.8)
            err = tempfile.TemporaryFile()
            self.p = subprocess.Popen(self.relay, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err)
            out = self.p.stdout
            if self.codec == "h264":          # D8: decoded on this side into the JPEG frames the grabber keeps
                self.dec = subprocess.Popen([shutil.which("ffmpeg"), *STREAM_DECODE.split()], stdin=self.p.stdout,
                                            stdout=subprocess.PIPE, stderr=err)
                self.p.stdout.close()          # the decoder owns the pipe now: the relay sees it close with it
                out = self.dec.stdout
            buf = b""
            while True:
                chunk = out.read1(1 << 16)
                if not chunk:
                    break
                frames, buf = split_jpegs(buf + chunk)
                if frames:
                    self.frames += len(frames); self.last = time.time()
                    self.on_frame(frames[-1])
            if self.dec is not None:
                self.dec.wait()
            self.p.wait()
            err.seek(0); self.why = err.read().decode("utf-8", "replace").strip()[-200:] or f"relay ended ({self.p.returncode})"
            if self.frames:
                break
            if "-W" in self.relay and any(w in self.why for w in FORWARD_REFUSED):
                FFMPEG_RELAY.add(self.host)          # D4: the next stream of this host relays through ffmpeg
                logger.warning("panel: %s refuses `ssh -W` (%s); its streams relay through ffmpeg", self.host, self.why)
                break
        if not self.stopped.is_set():
            logger.warning("panel: live stream of %s ended after %d frames: %s", self.host, self.frames, self.why)

    def alive(self, now=None):
        now = now or time.time()
        if self.stopped.is_set() or self.failed:
            return False
        if not self.started:
            return now - self.t0 < STREAM_TASK            # the task is still being made over SSH
        if not self.frames:
            return now - self.t0 < STREAM_START
        return now - self.last < STREAM_STALL

    def stop(self):
        self.stopped.set()
        for p in (self.p, self.dec):
            if p is not None and p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
        logger.info("panel: live stream of %s stopped after %d frames", self.host, self.frames)
        if self.port:          # a relay cut off while it starts never notices and keeps the capture: end both (measured)
            threading.Thread(target=self._cleanup, daemon=True, name=f"stream-end-{self.host}").start()

    def _cleanup(self):
        end_captures(Target(self.host), self.port)


def end_captures(t, port=None):
    """End desktape's live-stream captures on a Windows target: the one on `port`, or with None every one (a panel
    run's first stream: a capture left by an earlier run, whose viewer went without its ffmpeg noticing, kept new
    capture tasks from starting; measured 2026-11-18, panel-bandwidth D4). The number ended."""
    match = f"*tcp://127.0.0.1:{port}?listen=1*" if port else "*tcp://127.0.0.1:*?listen=1*"
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='ffmpeg.exe'\" | ? { $_.CommandLine -like "
          f"'{match}' }} | % {{ Stop-Process -Id $_.ProcessId -Force; 'ended ' + $_.ProcessId }}")
    try:
        r = t.sh("powershell -NoProfile -EncodedCommand " + base64.b64encode(ps.encode("utf-16-le")).decode())
        ended = [l for l in (r.stdout or "").splitlines() if l.startswith("ended ")]
        if ended:
            logger.info("panel: ended %d leftover ffmpeg of a stream on %s (port %s)", len(ended), t.host, port or "any")
        return len(ended)
    except Exception as e:
        logger.warning("panel: cleaning up streams on %s (port %s): %s", t.host, port or "any", e)
        return 0


def input_line(tool, args, mac=False):
    """panel-live D5: one driver-style key input as a line for desktape's own input helper; None when it has no
    equivalent (the driver then sends it). Windows: virtual-key codes; macOS: the helper's key names."""
    keys = [args["key"]] if tool == "press_key" else args.get("keys") if tool == "hotkey" else None
    if tool == "type_text":
        return "text " + base64.b64encode(args["text"].encode("utf-8")).decode()
    if not keys:
        return None
    if mac:
        names = [{"delete": "forwarddelete", "win": "cmd"}.get(k, k) for k in keys]
        known = set(MAC_KEY_NAMES)
        return "key " + "+".join(names) if all(n in known for n in names) else None
    vks = [WIN_VK.get(k) for k in keys]
    return "keys " + ",".join(str(v) for v in vks) if all(vks) else None


MAC_KEY_NAMES = ("cmd shift alt ctrl return tab space delete backspace escape forwarddelete home end pageup pagedown "
                 "left right down up / . , - = " + " ".join("abcdefghijklmnopqrstuvwxyz0123456789")).split()


class WinInput:
    """panel-live D5: desktape's keyboard helper in a Windows desktop session (real SendInput), reached by a relay over
    SSH; the first line is a token the panel leaves in a file there, so another local program cannot type."""

    def __init__(self, host):
        t = Target(host)
        self.host, self.port = host, random.SystemRandom().randint(*STREAM_PORTS)
        token = "%032x" % random.SystemRandom().getrandbits(128)
        exe = win_helper(t, WIN_INPUT_SRC)
        tok = f"%USERPROFILE%\\desktape\\input-{self.port}.token"
        t.sh(f'echo {token}> "{tok}"')
        tn = f"desktape-input-{self.port}"
        tr = HIDDEN + f"\\\"%USERPROFILE%\\{exe}\\\" serve {self.port} \\\"{tok}\\\""
        r = t.sh(f'schtasks /create /tn {tn} /tr "{tr}" /sc once /st 23:59 /it{rl_flag(t)} /f >nul '
                 f'&& schtasks /run /tn {tn} >nul & schtasks /delete /tn {tn} /f >nul')
        if r.returncode:
            raise RuntimeError(f"the input task did not start on {host}: {(r.stderr or r.stdout).strip()[-200:]}")
        # the relay is the same exe in the SSH session: PowerShell reads only the first line of a piped input (measured)
        self.err = tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace")
        self.p = subprocess.Popen(["ssh", "-o", "BatchMode=yes", *t.opts, host, f'"%USERPROFILE%\\{exe}" relay {self.port}'],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.err, text=True, bufsize=1)
        self.lines = queue.Queue()
        threading.Thread(target=Cua._read, args=(self.p.stdout, self.lines), daemon=True).start()
        try:
            ready = self.send(token, timeout=25)
        except Exception as e:
            ready = str(e)
        if ready != "ready":
            self.err.seek(0)
            why = self.err.read().strip()[-200:]
            self.close(); raise RuntimeError(f"the input helper on {host} did not answer ({ready}; {why})")
        logger.info("panel: keyboard helper on %s ready (port %d)", host, self.port)

    def send(self, line, timeout=5.0):
        self.p.stdin.write(line + "\n"); self.p.stdin.flush()
        out = self.lines.get(timeout=timeout)
        if out is None:
            raise RuntimeError("the input helper's connection closed")
        return out.strip()

    def alive(self):
        return self.p.poll() is None

    def close(self):
        try:
            self.p.stdin.close(); self.p.wait(timeout=3)
        except Exception as e:
            logger.warning("panel: closing the keyboard helper on %s: %s", self.host, e); self.p.kill()


class MacPointer:
    """panel-live D2: one SSH connection to desktape's input helper on a Mac, kept open while the pointer follows the
    mouse; each line is a move, posted as a real mouse-moved event (the driver's move does not raise the Dock)."""

    def __init__(self, host):
        t = Target(host)
        exe = mac_helper(t, MAC_INPUT_SRC)
        self.err = tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace")
        self.p = subprocess.Popen(["ssh", "-o", "BatchMode=yes", *t.opts, host, f'"$HOME/{exe}" serve'],
                                  stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=self.err, text=True, bufsize=1)
        logger.info("panel: pointer helper on %s started (pid %s)", host, self.p.pid)

    def alive(self):
        return self.p.poll() is None

    def move(self, x, y):
        self.send(f"move {x:.0f} {y:.0f}")

    def send(self, line):
        self.p.stdin.write(line + "\n"); self.p.stdin.flush()

    def close(self):
        try:
            self.p.stdin.close(); self.p.wait(timeout=3)
        except Exception as e:
            logger.warning("panel: closing the pointer helper: %s", e); self.p.kill()


class FrameGrabber:
    """One target's live screen (D6): the newest frame in memory, pulled with `get_desktop_state` under the
    panel's own session label, only while someone asks for frames; no lock. A driver daemon gone after a logout or
    reboot is started again, at most once every REVIVE_EVERY (panel-live D7)."""

    def __init__(self, host, audit_dir, connect=None):
        self.host, self.audit_dir = host, audit_dir
        self.revived = 0.0                  # panel-live D7: when the panel last started the target's driver daemon
        self.connect = connect or (lambda: self.open_driver(lambda autostart: Cua(host, self.audit_path(), autostart=autostart)))
        self.frame, self.at, self.error, self.ms = None, 0.0, None, None
        self.fps, self.size, self.wanted, self.thread = 1.0, 960, 0.0, None
        self.session, self.cua, self.fresh, self.frame_wh = None, None, False, None
        self.unchanged, self.rows = 0, None  # panel-bandwidth D2: unchanged driver frames in a row; the last one's rows
        self.mu = threading.Lock()
        self.io = threading.Lock()          # the frame connection
        self.kick = threading.Event()       # an input wants the next frame now
        self.mime, self.native, self.scale = "image/png", None, 1.0     # native: the screen in pixels (panel-live D1)
        self.inp, self.inp_session, self.inp_mu = None, None, threading.Lock()   # panel-live D1: input's own connection
        self.stream, self.stream_off_until, self.windows = None, 0.0, None       # panel-live D3
        self.codec = "h264" if shutil.which("ffmpeg") else "mjpeg"              # panel-live D8
        self.pointer, self.pointer_busy = None, False                            # panel-live D2, macOS
        self.keyboard, self.keyboard_busy, self.keyboard_off_until = None, False, 0.0   # panel-live D5, Windows
        self.helpers = connect is None      # a test's fake driver gets no helpers on a real machine

    def open_driver(self, make, now=None):
        """panel-live D7 (owner, 2026-11-08: "pár percenként figyelni ha lecsatlakozott"): a connection without a
        daemon start; when the daemon is gone, one start now and then at most once every REVIVE_EVERY."""
        try:
            return make(False)
        except RuntimeError as e:
            if not any(w in str(e) for w in (NO_DAEMON, MAC_NO_DAEMON, PIPE_REFUSED)):
                raise
            now = now or time.time()
            if now - self.revived < REVIVE_EVERY:
                raise
            self.revived = now
            logger.warning("panel: the driver daemon on %s is gone (a logout or reboot?); starting it again", self.host)
            return make(True)

    def audit_path(self):
        os.makedirs(self.audit_dir, exist_ok=True)
        return os.path.join(self.audit_dir, f"audit-{time.strftime('%Y-%m-%d')}.jsonl")

    def want(self, fps=1.0, size=960):
        """A viewer's ask. Several pages may watch one target (a grid and a zoomed view): the grabber serves the
        largest ask of the last few seconds, so they do not take turns (panel-live: a stream restarted each time)."""
        with self.mu:
            now = time.time()
            ask = (min(max(float(fps), FPS_RANGE[0]), FPS_RANGE[1]), int(min(max(int(size), SIZE_RANGE[0]), SIZE_RANGE[1])))
            self.asks = [a for a in getattr(self, "asks", []) if now - a[0] < ASK_WINDOW] + [(now, *ask)]
            self.fps = max(a[1] for a in self.asks)
            self.size = max(a[2] for a in self.asks)
            self.wanted = now
            if not (self.thread and self.thread.is_alive()):
                self.thread = threading.Thread(target=self._run, daemon=True, name=f"frames-{self.host}")
                self.thread.start()
                logger.info("panel: live screen of %s started (%.1f fps, %d px)", self.host, self.fps, self.size)

    def info(self):
        return {"at": self.at or None, "error": self.error, "ms": self.ms, "fps": self.fps, "size": self.size,
                "active": bool(self.thread and self.thread.is_alive()), "stream": bool(self.stream and self.stream.alive())}

    def screen(self):
        """The screen's native size in pixels: the driver's own report, else its last frame's size."""
        return self.native or self.frame_wh

    def _stream_wanted(self, now):
        if now < self.stream_off_until or self.host == "local":     # any rate (panel-bandwidth D1)
            return False
        if self.windows is None:
            try:
                self.windows = not Target(self.host).mac
            except Exception as e:
                logger.warning("panel: OS of %s unknown (%s); no stream", self.host, e); self.windows = False
        return self.windows

    def _stream_frame(self, jpeg):
        self.frame, self.at, self.error, self.mime, self.fresh = jpeg, time.time(), None, "image/jpeg", True

    def _stream_step(self):
        """One turn of the stream: start, watch, or give it up for driver frames. False: take a driver frame."""
        now = time.time()
        if not self._stream_wanted(now) or self.screen() is None:     # the native size comes from a driver frame
            self._stop_stream(); return False
        s = self.stream
        if s is not None and (s.fps != stream_fps(self.fps) or s.width != self.size):
            self._stop_stream(); s = None                      # the page asked for another rate or size
        if s is not None and not s.alive(now):
            why, ran = s.why or "no frame", s.frames
            self._stop_stream()
            if not ran and s.codec == "h264":    # D8: an ffmpeg there without libx264, or none here: MJPEG next
                self.codec = "mjpeg"
                logger.warning("panel: no H.264 stream from %s (%s); MJPEG from now on", self.host, why)
                return False
            if ran >= 50:                    # it ran, then ended (the capture's time limit, a hiccup): again at once
                logger.info("panel: live stream of %s ended after %d frames (%s); starting it again", self.host, ran, why)
                return False
            self.stream_off_until = now + STREAM_RETRY
            logger.warning("panel: no live stream from %s (%s); driver frames for %.0f s", self.host, why, STREAM_RETRY)
            return False
        if s is None:
            try:
                self.stream = s = LiveStream(self.host, stream_fps(self.fps), self.size, self._stream_frame,
                                                 codec=self.codec)
            except Exception as e:
                self.stream_off_until = now + STREAM_RETRY
                logger.warning("panel: no live stream from %s (%s); driver frames for %.0f s", self.host, e, STREAM_RETRY)
                return False
        if not s.frames:
            return False                     # starting: driver frames until the stream delivers
        with self.io:                        # the driver's frame connection rests while the stream runs
            if self.cua is not None:
                close_quietly(self.cua, self.host); self.cua = None
        self.kick.wait(0.25); self.kick.clear()
        return True

    def _stop_stream(self):
        if self.stream is not None:
            self.stream.stop(); self.stream = None
            self.mime = "image/png"

    def mac_move(self, x, y):
        """A move on a Mac through the pointer helper; started in the background, moves dropped until it runs."""
        if self.pointer is not None and self.pointer.alive():
            if x is None:
                return
            try:
                self.pointer.move(x, y); return
            except (OSError, ValueError) as e:
                logger.warning("panel: pointer helper on %s: %s", self.host, e)
        if self.pointer_busy:
            return
        self.pointer_busy = True

        def start():
            try:
                if self.pointer is not None:
                    self.pointer.close()
                self.pointer = MacPointer(self.host)
            except Exception as e:
                logger.warning("panel: no pointer helper on %s: %s", self.host, e)
            finally:
                self.pointer_busy = False
        threading.Thread(target=start, daemon=True, name=f"pointer-{self.host}").start()

    def helper_ready(self):
        """panel-live D5: the target's own input helper (Windows: the keyboard helper; macOS: the pointer helper,
        which also types), or None while it starts in the background; the driver sends meanwhile."""
        mac = Target(self.host).mac
        h = self.pointer if mac else self.keyboard
        if h is not None and h.alive():
            return h
        if mac:
            self.mac_move(None, None)          # starts it; a None move is not sent
            return None
        if self.keyboard_busy or time.time() < self.keyboard_off_until or self.host == "local":
            return None
        self.keyboard_busy = True

        def start():
            try:
                if self.keyboard is not None:
                    self.keyboard.close()
                self.keyboard = WinInput(self.host)
            except Exception as e:
                self.keyboard, self.keyboard_off_until = None, time.time() + STREAM_RETRY
                logger.warning("panel: no keyboard helper on %s (%s); the driver types for %.0f s", self.host, e, STREAM_RETRY)
            finally:
                self.keyboard_busy = False
        threading.Thread(target=start, daemon=True, name=f"keyboard-{self.host}").start()
        return None

    def close_input(self):
        with self.inp_mu:
            if self.inp is not None:
                close_quietly(self.inp, self.host); self.inp = None
        if self.pointer is not None:
            self.pointer.close(); self.pointer = None
        if self.keyboard is not None:
            self.keyboard.close(); self.keyboard = None

    def _run(self):
        try:
            while time.time() - self.wanted < FRAME_IDLE:
                if self._stream_step():
                    continue
                t0 = time.time()
                try:
                    with self.io:
                        if self.cua is None:
                            self.cua, self.fresh = self.connect(), False
                            self.cua.summarize = {"get_desktop_state"}       # panel-polish D7
                            # the driver ends a session with its connection and refuses its label after that
                            # (measured 2026-11-07: "session has ended … use a new session label"): one per connection
                            self.session = f"desktape-panel-{os.getpid()}-{int(time.time() * 1000)}"
                        self.cua.call("get_desktop_state", {"max_image_dimension": self.size, "session": self.session},
                                      timeout=10)
                        img = next((c for c in self.cua.last.get("content", []) if c.get("type") == "image"), None)
                        if not img:
                            raise RuntimeError("the driver returned no screen image")
                        new = base64.b64decode(img["data"])
                        rows = png_rows(new)
                        self.unchanged = self.unchanged + 1 if new == self.frame or frame_same(self.rows, rows) else 0
                        self.rows = rows
                        self.frame, self.at, self.error = new, time.time(), None
                        self.mime = img.get("mimeType") or "image/png"
                        if self.frame[:8] == b"\x89PNG\r\n\x1a\n":
                            self.frame_wh = tuple(int.from_bytes(self.frame[i:i + 4], "big") for i in (16, 20))
                        sc = self.cua.last.get("structuredContent") or {}
                        if sc.get("screenshot_original_width") and sc.get("screenshot_original_height"):
                            self.native = (int(sc["screenshot_original_width"]), int(sc["screenshot_original_height"]))
                            self.scale = float(sc.get("scale_factor") or 1.0) or 1.0
                        self.fresh = True            # input may now use this connection's coordinates
                    self.ms = int((time.time() - t0) * 1000)
                except Exception as e:          # any failure shows on the tile; the grabber retries
                    self.error = str(e)[:300]
                    logger.warning("panel: no frame from %s: %s", self.host, self.error)
                    with self.io:
                        if self.cua is not None:
                            close_quietly(self.cua, self.host)
                            self.cua, self.fresh = None, False
                    time.sleep(FRAME_RETRY)
                    continue
                if self.kick.wait(max(0.0, driver_gap(self.fps, self.unchanged) - (time.time() - t0))):
                    self.unchanged = 0           # an input: the asked rate again (panel-bandwidth D2)
                self.kick.clear()
        finally:
            self._stop_stream()
            with self.io:
                if self.cua is not None:
                    close_quietly(self.cua, self.host)
                    self.cua, self.fresh = None, False
            self.close_input()
            logger.info("panel: live screen of %s stopped (nobody watching for %.0f s)", self.host, FRAME_IDLE)


def control_call(op, body):
    """panel-control D1: a page event as (tool, args, secret); ValueError for anything else."""
    num = lambda k: float(body[k]) if isinstance(body.get(k), (int, float)) else (_ for _ in ()).throw(
        ValueError(f"{op} needs a number {k}"))
    if op == "click":
        button = body.get("button", "left")
        if button not in ("left", "right", "middle"):
            raise ValueError(f"unknown button {button!r}")
        return "click", {"x": round(num("x")), "y": round(num("y")), "button": button,
                         "count": min(max(int(body.get("count") or 1), 1), 3)}, False
    if op == "scroll":
        if body.get("direction") not in ("up", "down", "left", "right"):
            raise ValueError("scroll needs a direction: up, down, left or right")
        return "scroll", {"x": round(num("x")), "y": round(num("y")), "direction": body["direction"],
                          "amount": min(max(int(body.get("amount") or 1), 1), 10)}, False
    if op == "drag":
        return "drag", {"from_x": round(num("from_x")), "from_y": round(num("from_y")), "to_x": round(num("to_x")),
                        "to_y": round(num("to_y")), "button": "left",
                        "duration_ms": int(min(max(float(body.get("duration_ms") or 500), 100), 3000))}, False
    if op == "move":                    # panel-live D2: the pointer follows the mouse
        return "move_cursor", {"x": round(num("x")), "y": round(num("y"))}, False
    if op == "type":
        text = body.get("text")
        if not isinstance(text, str) or not text or len(text) > 500:
            raise ValueError("type needs a text of 1 to 500 characters")
        return "type_text", {"text": text}, True
    if op == "key":
        key = str(body.get("key") or "").lower()
        if key not in CONTROL_KEYS and not re.fullmatch(r"[a-z0-9]", key):
            raise ValueError(f"unknown key {key!r}")
        return "press_key", {"key": key}, False
    if op == "hotkey":
        keys = [str(k).lower() for k in body.get("keys") or []]
        if not (2 <= len(keys) <= 4) or not set(keys[:-1]) <= CONTROL_MODS or \
                (keys[-1] not in CONTROL_KEYS and not re.fullmatch(r"[a-z0-9]", keys[-1])):
            raise ValueError(f"not a key combination: {keys}")
        return "hotkey", {"keys": keys}, False
    raise ValueError(f"unknown control operation {op!r}")


NOT_IN_FRONT = "which is not the app in front"      # the macOS driver's refusal of a desktop click (2026-11-27)


def mac_helper_click(g, args, refused, wait=10.0):
    """panel-mac-click D2/D3: a person's click from the panel that the driver refused on a Mac (a system prompt it does
    not see), sent as a real click through desktape's own input helper at the same point, in screen points."""
    h, end = g.helper_ready(), time.time() + wait
    while h is None and time.time() < end:
        time.sleep(0.25)
        h = g.helper_ready()
    if h is None:
        raise RuntimeError(f"{str(refused)[:200]} — the input helper is starting; click again")
    x, y = args["x"] / g.scale, args["y"] / g.scale
    try:                        # real-click-policy D5: who owns what the person clicked, measured before it closes
        at = [{k: w.get(k) for k in ("app", "pid", "layer", "window_id")} for w in mac_front_at(g.host, x, y)][:2]
    except Exception as e:
        at = None
        logger.warning("panel: the window at %.0f,%.0f on %s not read: %s", x, y, g.host, e)
    t0 = time.time()
    h.send(f"click {x:.0f} {y:.0f} {args.get('button', 'left')} {args.get('count', 1)}")
    with g.inp_mu:              # one audit line per click, not a per-minute count: a person answered a system prompt
        if g.inp is not None and getattr(g.inp, "audit", None) is not None:
            g.inp.audit.write(json.dumps({"ts": round(t0, 3), "tool": "helper click", "ok": True,
                                          "args": {"x": round(x), "y": round(y), "button": args.get("button", "left"),
                                                   "count": args.get("count", 1)},
                                          "ms": int((time.time() - t0) * 1000), "why": "driver: not in front",
                                          "at": at}, ensure_ascii=False) + "\n")
            g.inp.audit.flush()
    logger.info("panel: the driver refused a click on %s at %.0f,%.0f (not in front); sent through the input helper "
                "(at the point: %s)", g.host, x, y, at)


def grabber_act(g, op, body):
    """Send one input on the grabber's input connection (panel-live D1), at the native screen point that matches the
    point on the page's frame, then ask for a frame. A move on a Mac goes to the pointer helper (D2)."""
    tool, args, secret = control_call(op, body)
    if not g.fresh or not g.frame:
        raise RuntimeError("no live screen yet; wait for the next frame")
    screen, seen = g.screen(), (body.get("w"), body.get("h"))
    if not all(isinstance(v, (int, float)) and v > 0 for v in seen):
        seen = g.frame_wh                   # the page sent no frame size: the driver's own last frame
    if screen and seen and tuple(seen) != tuple(screen):
        for kx, ky in (("x", "y"), ("from_x", "from_y"), ("to_x", "to_y")):
            if kx in args:
                args[kx], args[ky] = round(args[kx] * screen[0] / seen[0]), round(args[ky] * screen[1] / seen[1])
        logger.debug("panel: %s point scaled from a %sx%s frame to the %sx%s screen", op, *seen, *screen)
    if op == "move" and Target(g.host).mac:
        g.mac_move(args["x"] / g.scale, args["y"] / g.scale)       # the helper works in screen points
        return
    if tool in ("press_key", "hotkey", "type_text") and g.host != "local" and g.helpers:
        mac = Target(g.host).mac
        line = input_line(tool, args, mac=mac)
        h = g.helper_ready() if line else None
        if h is not None:
            t0 = time.time()
            try:
                out = h.send(line) if mac else h.send(line, timeout=5)
                if mac or (out or "").startswith("ok"):
                    with g.inp_mu:
                        if g.inp is not None:
                            g.inp.count_call(f"helper {tool}", t0, int((time.time() - t0) * 1000))
                    g.wanted = time.time(); g.kick.set()
                    return
                logger.warning("panel: the input helper on %s answered %r; the driver sends it", g.host, out)
            except Exception as e:
                logger.warning("panel: the input helper on %s failed (%s); the driver sends it", g.host, e)
                if mac:
                    g.pointer = None
                else:
                    g.keyboard = None
    refused = None
    for attempt in (1, 2):
        with g.inp_mu:
            if g.inp is None:
                g.inp = g.connect()
                g.inp.summarize = {"move_cursor", "helper press_key", "helper hotkey", "helper type_text"}   # not steps (D2, D5)
                INPUT_SESSIONS[0] += 1          # unique even when two are made within one millisecond
                g.inp_session = f"desktape-panel-input-{os.getpid()}-{int(time.time() * 1000)}-{INPUT_SESSIONS[0]}"
                try:      # D5: the agent cursor's glide made each click 0.4-0.9 s and keys after it stall (measured)
                    g.inp.call("set_agent_cursor_enabled", {"enabled": False, "session": g.inp_session}, timeout=10)
                except Exception as e:
                    logger.warning("panel: agent cursor of the input session on %s left on: %s", g.host, e)
            sent = {**args, "scope": "desktop", "session": g.inp_session}
            try:
                try:
                    g.inp.call(tool, sent, secret=secret, timeout=10)
                except RuntimeError as e:
                    if tool == "click" and NOT_IN_FRONT in str(e) and Target(g.host).mac:
                        refused = e         # panel-mac-click D1: a system prompt the driver does not see
                        break
                    if "background_unavailable" not in str(e):
                        raise
                    logger.info("panel: %s on %s needs foreground delivery; repeating it", tool, g.host)
                    g.inp.call(tool, {**sent, "delivery_mode": "foreground"}, secret=secret, timeout=10)
                break
            except Exception as e:
                ended = "session has ended" in str(e)      # the driver ended the session (measured 2026-11-11)
                if ended or "connection closed" in str(e) or isinstance(e, (CallBlocked, OSError)):
                    close_quietly(g.inp, g.host); g.inp = None           # the next input opens a new one
                if not (ended and attempt == 1):
                    raise
                logger.info("panel: the input session on %s had ended; %s again in a new one", g.host, tool)
    if refused is not None:
        mac_helper_click(g, args, refused)
    if op != "move":
        g.wanted = time.time()
        g.kick.set()


def panel_status(rows, grabbers=None, reach=None, now=None, directory=None, alive=pid_alive, controls=None,
                 control_enabled=False, started=None):
    """/api/status (D5): every target's profile, lock, bookings, recent activity, SSH probe and frame state; `started`
    tells a page that a new panel answers (panel-live D6), whose token its own page no longer has."""
    now = now or time.time()
    acts = read_activity(directory)
    out = []
    for name, host, t in rows:
        lk = BoxLock(host, directory, alive=alive, now=lambda: now)
        cur, lock = lk.read(), None
        if cur:
            running = alive(cur.get("pid"))
            lock = {k: cur.get(k) for k in ("label", "command", "since", "until", "state", "step", "strikes", "error",
                                             "last_ok_at", "updated", "stuck")}
            lock.update(running=running, held=running or (cur.get("until") or 0) > now,
                        pid=cur.get("pid") if running else None,
                        took_from=(cur.get("took_from") or {}).get("label"))
        bookings = [{k: b.get(k) for k in ("id", "label", "from", "until", "note")} for b in lk.read_bookings()]
        out.append({"name": name, "host": host, "label": t.get("label"), "note": t.get("note"),
                    "os": t.get("os") or TARGET_OS.get(host), "lock": lock, "bookings": bookings,
                    "booked_now": next((b for b in bookings if b["from"] <= now < b["until"]), None),
                    "activity": [x for x in acts if x.get("target") == host][-40:][::-1],   # the page folds runs
                    "reach": (reach or {}).get(host),
                    "frame": grabbers[name].info() if grabbers and name in grabbers else None,
                    "control": {"since": controls[name]["since"], "override": controls[name].get("override")}
                                if controls and name in controls else None})
    return {"now": now, "targets": out, "control_enabled": bool(control_enabled), "started": started}


def block_fields(lk, x):
    """panel-polish D4: who keeps the panel out, as fields the page words in its own language."""
    if x.get("booking"):
        b = x["booking"]
        return {"kind": "booked", "label": b.get("label"), "until": b.get("until"), "note": b.get("note"),
                "takeover": False}
    return {"kind": "held", "label": x.get("label"), "command": x.get("command"), "until": x.get("until"),
            "running": bool(lk.alive(x.get("pid"))), "takeover": lk.lease_only(x)}


def host_allowed(header, allowed):
    """D5: refuse a Host header that names another host (DNS rebinding); `allowed` None accepts any."""
    if allowed is None:
        return True
    h = (header or "").strip().lower()
    h = h[1:h.index("]")] if h.startswith("[") and "]" in h else h.rsplit(":", 1)[0] if h.count(":") == 1 else h
    return h in allowed


class PanelState:
    def __init__(self, bind, probe=True):
        self.allowed = LOOPBACK if bind in LOOPBACK else None
        self.token = "%032x" % random.SystemRandom().getrandbits(128)    # panel-control D3
        self.started = time.time()                                           # panel-live D6
        self.find_at = {}           # host -> when the panel last looked for it on the network (find-moved-target D3)
        self.controls = {}          # name -> {"lk": BoxLock, "since": t, "last": t, "override": "booked"|"held"?}
        self.audit_dir = os.path.join(os.path.dirname(lock_dir()), "panel")
        self.grabbers, self.reach, self._rows = {}, {}, []
        self.mu, self.stopping = threading.Lock(), threading.Event()
        cutoff = time.time() - PANEL_AUDIT_DAYS * 86400
        for f in glob.glob(os.path.join(self.audit_dir, "audit-*.jsonl")):
            if os.path.getmtime(f) < cutoff:
                os.remove(f); logger.info("panel: removed the old frame audit %s", f)
        if probe:
            threading.Thread(target=self._probe_loop, daemon=True, name="reach").start()
            threading.Thread(target=self._control_watch, daemon=True, name="control-idle").start()

    # ---- control (panel-control D2) ----

    def control(self, name, body):
        """(HTTP code, JSON) for one control request."""
        if self.allowed is None:
            return 403, {"error": "control works only when the panel listens on this machine (127.0.0.1)"}
        g = self.grabber(name)
        if not g:
            return 404, {"error": f"no target {name!r}"}
        op = body.get("op")
        with self.mu:
            ctl = self.controls.get(name)
        if op == "stop":
            self.control_stop(name, "switched off")
            return 200, {"on": False}
        if ctl is None:
            lk = BoxLock(g.host)
            lk.holder, lk.label, lk.keeps = f"panel-{os.getpid()}", "panel", True
            took = None
            other = lk.try_acquire("panel control", take_lease=bool(body.get("takeover")))
            if other:
                blk = block_fields(lk, other)
                if not body.get("override"):
                    # panel-override D2: the refusal tells the page there is a way in for a person
                    return 409, {"error": f"{g.host} is {describe_block(other)}", "block": blk, "override": True}
                ctl = {"lk": lk, "since": time.time(), "last": time.time(), "override": blk["kind"]}   # D1: no lock
            else:
                ctl = {"lk": lk, "since": time.time(), "last": time.time()}
                took = (lk.read() or {}).get("took_from")
            with self.mu:
                self.controls[name] = ctl
            if took:
                lk.log("control-takeover", replaced=took.get("label"), replaced_holder=took.get("holder"))
            lk.log("control-start", **({"override": ctl["override"]} if ctl.get("override") else {}))
            if getattr(g, "helpers", False):
                g.helper_ready()                  # panel-live D5: the keyboard helper starts now, not at the first key
            logger.info("panel: control of %s taken%s", g.host, f" over the lease of {took.get('label')}" if took else "")
            if op == "start":
                return 200, {"on": True}
        elif op == "start":
            return 200, {"on": True}
        # renews the lock; ours unless the file was removed. A move only every 5 s (panel-live D2: many a second).
        # Overriding holds no lock, so it renews nothing and never takes one (panel-override D1).
        if not ctl.get("override"):
            renew = op != "move" or time.time() - ctl.get("renewed", 0) >= 5
            other = ctl["lk"].try_acquire("panel control") if renew else None
            if renew and not other:
                ctl["renewed"] = time.time()
            if other:
                self.control_stop(name, "lock lost")
                return 409, {"error": f"{g.host} is {describe_block(other)}", "block": block_fields(ctl["lk"], other)}
        ctl["last"] = time.time()
        try:
            grabber_act(g, op, body)
        except ValueError as e:
            return 400, {"error": str(e)}
        except Exception as e:      # the driver's answer goes to the page
            logger.warning("panel: %s on %s failed: %s", op, g.host, e)
            return 502, {"error": str(e)[:300]}
        return 200, {"on": True}

    def control_stop(self, name, why):
        with self.mu:
            ctl = self.controls.pop(name, None)
        if ctl:
            g = self.grabbers.get(name)
            if g is not None:                     # the helpers and the input connection go with control (D2, D5):
                g.close_input()                   # its driver session does not outlive it (measured 2026-11-11)
            if ctl.get("override"):               # panel-override D1: nothing was held, nothing to unlock
                logger.info("panel: overriding control of %s ended (%s)", ctl["lk"].host, why)
            else:
                why_not = ctl["lk"].unlock()
                logger.info("panel: control of %s given back (%s)%s", ctl["lk"].host, why,
                            f": {why_not}" if why_not else "")
            ctl["lk"].log("control-end", why=why, seconds=round(time.time() - ctl["since"], 1))

    def expire_controls(self, now=None):
        now = now or time.time()
        for name, ctl in list(self.controls.items()):
            if now - ctl["last"] > CONTROL_IDLE:
                self.control_stop(name, f"no input for {CONTROL_IDLE:.0f} s")

    def _control_watch(self):
        while not self.stopping.wait(5):
            self.expire_controls()

    def rows(self):
        try:
            cfg = load_targets()
            for name in cfg["targets"]:
                choose_target(None, name, {}, cfg)        # the profile's SSH key and declared OS
            self._rows = known_hosts(cfg)
        except ValueError as e:
            logger.warning("panel: targets file not read (%s); showing the last good list", e)
        return self._rows

    def grabber(self, name):
        with self.mu:
            host = next((h for n, h, _ in self._rows or self.rows() if n == name), None)
            old = self.grabbers.get(name)
            if old is not None and host and old.host != host:
                # a target moved (a DHCP address, a new ssh alias): the old grabber would keep the old host forever
                logger.info("panel: %s moved from %s to %s; its live screen follows", name, old.host, host)
                old.wanted = 0.0; old.kick.set()          # its loop ends at the next check
                del self.grabbers[name]
            if name not in self.grabbers:
                if not host:
                    return None
                self.grabbers[name] = FrameGrabber(host, self.audit_dir)
            return self.grabbers[name]

    def _probe_loop(self):
        while not self.stopping.is_set():
            hosts = {h for _, h, _ in self.rows()}
            threads = [threading.Thread(target=lambda h=h: self.reach.__setitem__(h, probe(h)), daemon=True)
                       for h in hosts]
            for th in threads:
                th.start()
            for th in threads:
                th.join(10)
            now = time.time()
            for h in hosts:             # find-moved-target D3: an unreachable target may have moved
                if (self.reach.get(h) or {}).get("ok") is False and now - self.find_at.get(h, 0) >= FIND_EVERY:
                    self.find_at[h] = now
                    threading.Thread(target=self.find_moved, args=(h,), daemon=True, name=f"find-{h}").start()
            self.stopping.wait(REACH_EVERY)

    def find_moved(self, h, find=find_target, save=write_found, endpoint=ssh_endpoint):
        """D3: look for a silent target by its pinned host key; use the address it shows up on."""
        try:
            ip, keyname, tried = find(h)
        except (ValueError, OSError, subprocess.SubprocessError) as e:
            logger.debug("panel: %s not searched: %s", h, e)
            return None
        if not ip:
            logger.info("panel: %s does not answer, and no machine on the local network shows its host key "
                        "(%d with the port open)", h, len(tried))
            return None
        cur = endpoint(h)
        if cur and cur[0] == ip:
            return None                   # the same address: the machine is there but silent
        logger.warning("panel: %s moved from %s to %s (found by its host key); connecting there", h,
                       cur[0] if cur else "?", ip)
        save(h, {"address": ip, "keyname": keyname, "found": round(time.time())})
        return ip


def panel_handler(state):
    from http.server import BaseHTTPRequestHandler
    from urllib.parse import urlsplit, parse_qs, unquote

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            logger.debug("panel: " + fmt, *args)

        def send(self, code, body, ctype, **headers):
            self.send_response(code)
            for k, v in {"Content-Type": ctype, "Content-Length": str(len(body)), "Cache-Control": "no-store",
                         "X-Content-Type-Options": "nosniff", **headers}.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if not host_allowed(self.headers.get("Host"), state.allowed):
                logger.warning("panel: refused a request for host %r", self.headers.get("Host"))
                return self.send(403, b"forbidden host\n", "text/plain")
            u, q = urlsplit(self.path), parse_qs(urlsplit(self.path).query)
            if u.path in ("/", "/index.html"):
                page = open(PANEL_HTML, "rb").read().replace(b"__PANEL_TOKEN__", getattr(state, "token", "").encode())
                return self.send(200, page, "text/html; charset=utf-8")
            if u.path == "/api/status":
                body = panel_status(state.rows(), state.grabbers, state.reach, controls=getattr(state, "controls", None),
                                    control_enabled=state.allowed is not None and hasattr(state, "control"),
                                    started=getattr(state, "started", None))
                return self.send(200, json.dumps(body, ensure_ascii=False).encode("utf-8"), "application/json")
            m = re.fullmatch(r"/frame/([^/]+)", u.path)
            if m:
                g = state.grabber(unquote(m.group(1)))
                if not g:
                    return self.send(404, b"no such target\n", "text/plain")
                try:
                    g.want(float(q.get("fps", ["1"])[0]), int(float(q.get("size", ["960"])[0])))
                except ValueError:
                    return self.send(400, b"fps and size are numbers\n", "text/plain")
                info = {"X-Frame-At": str(g.at or 0), "X-Frame-Error": (g.error or "").encode("ascii", "replace").decode()[:200]}
                if not g.frame:
                    return self.send(503, (g.error or "no frame yet").encode("utf-8"), "text/plain; charset=utf-8", **info)
                if q.get("since", [""])[0] == str(g.at):      # panel-live D4: the page has this one; asked often
                    return self.send(204, b"", "text/plain", **info)
                return self.send(200, g.frame, getattr(g, "mime", "image/png"), **info)
            return self.send(404, b"not found\n", "text/plain")

        def do_POST(self):
            """panel-control D3: loopback only, the page's token, a loopback Origin."""
            from urllib.parse import urlsplit, unquote
            refuse = lambda why: (logger.warning("panel: control refused: %s", why),
                                  self.send(403, json.dumps({"error": why}).encode(), "application/json"))[1]
            if not host_allowed(self.headers.get("Host"), state.allowed) or state.allowed is None:
                return refuse("not on this machine")
            origin = self.headers.get("Origin")
            if origin and (urlsplit(origin).hostname or "") not in LOOPBACK:
                return refuse(f"foreign origin {origin}")
            if not getattr(state, "token", None) or self.headers.get("X-Panel-Token") != state.token:
                return refuse("missing or wrong page token")
            m = re.fullmatch(r"/control/([^/]+)", urlsplit(self.path).path)
            if not m:
                return self.send(404, b"not found\n", "text/plain")
            n = int(self.headers.get("Content-Length") or 0)
            if n > 65536:
                return self.send(413, b"too large\n", "text/plain")
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
                assert isinstance(body, dict)
            except (ValueError, AssertionError):
                return self.send(400, b'{"error": "a JSON object"}', "application/json")
            code, out = state.control(unquote(m.group(1)), body)
            return self.send(code, json.dumps(out, ensure_ascii=False).encode("utf-8"), "application/json")

    return Handler


def cmd_panel(a):
    """booking-and-panel D5: serve the panel until Ctrl+C or SIGTERM."""
    from http.server import ThreadingHTTPServer
    import signal
    state = PanelState(a.bind)
    state.rows()
    try:
        srv = ThreadingHTTPServer((a.bind, a.port), panel_handler(state))
    except OSError as e:
        state.stopping.set()
        print(f"desktape: panel: cannot listen on {a.bind}:{a.port} ({e.strerror or e}); pass another --port",
              file=sys.stderr)
        return 1
    srv.daemon_threads = True
    if state.allowed is None:
        logger.warning("panel: listening on %s, not only this machine: anyone who reaches it sees every screen", a.bind)
    shown = "127.0.0.1" if a.bind in LOOPBACK else a.bind
    print(f"desktape panel: http://{shown}:{a.port}/  (live screens: http://{shown}:{a.port}/#cctv; Ctrl+C stops it)",
          flush=True)
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        logger.info("panel: stopping")
    finally:
        state.stopping.set()
        for name in list(state.controls):
            state.control_stop(name, "panel stopped")
        srv.server_close()
    return 0


# ---- offline selftest --------------------------------------------------------------------------

def selftest_fast_box_use():
    """fast-box-use: the controller-side wait (D1-D3) and the line of waiters (D5); D4 is in selftest_booking_panel."""
    level = logger.level
    logger.setLevel(logging.CRITICAL)
    keys = ("DESKTAPE_HOLDER", "CLAUDE_CODE_SESSION_ID", "DESKTAPE_LABEL", "XDG_STATE_HOME", "DESKTAPE_QUEUE")
    env = {k: os.environ.pop(k, None) for k in keys}
    try:
        # D1: the loop: a held condition ends it, a failed poll is "not yet", the timeout ends it unsuccessfully
        clock = [0.0]
        answers = iter([RuntimeError("no window titled 'Claude' (waited 1 s)"), (False, "t1"), (True, "t2")])

        def poll():
            x = next(answers)
            if isinstance(x, Exception):
                raise x
            return x
        sleep = lambda s: clock.__setitem__(0, clock[0] + s)
        held, took, polls, last = wait_loop(poll, 10, 60, now=lambda: clock[0], sleep=sleep)
        assert held and took == 20 and polls == 3 and last == "t2", (held, took, polls, last)
        clock[0] = 0.0
        held, took, polls, last = wait_loop(lambda: (False, "same"), 10, 60, now=lambda: clock[0], sleep=sleep)
        assert not held and polls == 7 and took == 60 and last == "same", (held, took, polls)

        # D2: the conditions and limits
        ns = lambda **k: argparse.Namespace(**{"for_": None, "gone": None, "window": None, "every": "10",
                                               "timeout": "30m", **k})
        assert wait_condition(ns(window="Setup"), None) == ("window", None)
        assert wait_condition(ns(for_="Needs your approval"), None) == ("for", {"label": "Needs your approval"})
        assert wait_condition(ns(gone='{label: Stop, role: Button}'), None) == ("gone", {"label": "Stop", "role": "Button"})
        amap = {"app": "x", "window": "Claude", "elements": {"stop": {"label": "Stop response", "role": "Button"}}}
        assert wait_condition(ns(gone="@stop"), amap)[1]["label"] == "Stop response"
        for bad in (ns(), ns(for_="a", gone="b")):
            try:
                wait_condition(bad, None); raise AssertionError("expected SystemExit")
            except SystemExit:
                pass
        assert wait_limits(ns(every="2", timeout="4h")) == (2.0, 4 * 3600.0)
        assert wait_limits(ns(every="30s", timeout="70m")) == (30.0, 4200.0)
        for bad in (ns(every="1"), ns(timeout="5h")):
            try:
                wait_limits(bad); raise AssertionError("expected SystemExit")
            except SystemExit:
                pass

        # D1: one poll reads a window on its own connection and closes it
        class Fake:
            def __init__(self, labels, wins=("Claude",)):
                self.labels, self.wins, self.closed = labels, wins, False
            def call(self, tool, args, secret=False, timeout=None):
                if tool == "list_windows":
                    return {"windows": [{"title": t, "pid": 7, "window_id": i} for i, t in enumerate(self.wins)]}, ""
                if tool == "get_window_state":
                    tree = '- Window "Claude"\n' + "\n".join(f'  - [{i}] Button "{l}"' for i, l in enumerate(self.labels))
                    return {"elements": [{"label": l, "role": "Button", "element_index": i}
                                         for i, l in enumerate(self.labels)]}, tree
                return {}, "ok"
            def close(self):
                self.closed = True
        f = Fake(["Needs your approval"])
        assert wait_poll(lambda: f, "Claude", "for", {"label": "Needs", "prefix": True})[0] and f.closed
        assert not wait_poll(lambda: Fake(["Run now"]), "Claude", "for", {"label": "Needs your approval"})[0]
        assert wait_poll(lambda: Fake(["Run now"]), "Claude", "gone", {"label": "Stop"})[0]
        assert not wait_poll(lambda: Fake(["Stop"]), "Claude", "gone", {"label": "Stop"})[0]
        assert wait_poll(lambda: Fake([], ("Claude", "Setup")), "Setup", "window", None) == (True, None)
        f = Fake([], ("Claude",))
        try:
            wait_poll(lambda: f, "Setup", "window", None); raise AssertionError("expected RuntimeError")
        except RuntimeError as e:
            assert "no window titled" in str(e) and f.closed       # not yet, and the connection is closed

        # D5: the line of waiters
        with tempfile.TemporaryDirectory() as d:
            clock, live = [time.time()], set()

            def as_(holder, label):
                os.environ["DESKTAPE_HOLDER"], os.environ["DESKTAPE_LABEL"] = holder, label
                return BoxLock("user@box", d, alive=lambda p: p in live, now=lambda: clock[0])
            p, q, r = as_("P", "proj-p"), as_("Q", "proj-q"), as_("R", "proj-r")
            assert p.try_acquire("look") is None; p.release()          # P's lease
            qpid, rpid = os.getpid() + 200001, os.getpid() + 200002
            live |= {qpid, rpid}
            p._write_queue([{"holder": "Q", "label": "proj-q", "pid": qpid, "since": clock[0]},
                            {"holder": "R", "label": "proj-r", "pid": rpid, "since": clock[0] + 1}])
            assert p.try_acquire("look") is None; p.release()          # the holder's own next command is not held up
            clock[0] += LEASE + 1                                        # P's lease is over
            blk = r.try_acquire("act x")
            assert blk.get("queued", {}).get("label") == "proj-q" and "waits in line" in describe_block(blk), blk
            assert q.try_acquire("look") is None                        # the first waiter goes first, and leaves
            assert [w["holder"] for w in q._read_queue()] == ["R"]
            q.release(); clock[0] += LEASE + 1
            assert r.try_acquire("act x") is None and not os.path.exists(r.queue_path)
            r.release(); r.unlock()
            # a waiter that died is dropped
            p._write_queue([{"holder": "Q", "label": "proj-q", "pid": os.getpid() + 200009, "since": clock[0]}])
            assert r.try_acquire("look") is None and not r._read_queue()
            r.release(); r.unlock()
            # a project inside its own booking does not wait behind the line
            p._write_queue([{"holder": "Q", "label": "proj-q", "pid": qpid, "since": clock[0]}])
            p.book(clock[0], 1800)
            assert p.try_acquire("look") is None, "booking beats the line"
            p.release(); p.unlock(); p.unbook(None)
            # queue_join puts this session in line once and names its place; leaving takes it out
            q._write_queue([{"holder": "R", "label": "proj-r", "pid": rpid, "since": clock[0]}])
            assert q.queue_join() == 2 and q.queue_join() == 2
            q.queue_leave(); assert [w["holder"] for w in q._read_queue()] == ["R"]
            # queue_wanted: the flag, the environment, the limit
            assert queue_wanted(argparse.Namespace()) is None
            assert queue_wanted(argparse.Namespace(wait_queue=True, queue_max="10m")) == 600
            os.environ["DESKTAPE_QUEUE"] = "1"
            assert queue_wanted(argparse.Namespace()) == 3600
    finally:
        for k, v in env.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v
        logger.setLevel(level)


def selftest_booking_panel():
    """booking-and-panel: bookings and their limits, the lock's booking rules, the activity log, the panel."""
    level = logger.level
    logger.setLevel(logging.CRITICAL)
    keys = ("DESKTAPE_HOLDER", "CLAUDE_CODE_SESSION_ID", "DESKTAPE_LABEL", "XDG_STATE_HOME", "DESKTAPE_TARGETS")
    env = {k: os.environ.pop(k, None) for k in keys}
    global FRAME_IDLE, FRAME_RETRY
    idle0, retry0 = FRAME_IDLE, FRAME_RETRY
    try:
        assert parse_duration("45m") == 2700 and parse_duration("2h") == 7200 and parse_duration("1h30m") == 5400
        assert parse_duration("90") == 5400 and parse_duration("30s") == 30
        for bad in ("", "abc", "h"):
            try:
                parse_duration(bad); raise AssertionError(f"expected ValueError for {bad!r}")
            except ValueError:
                pass
        base = time.mktime((2026, 11, 7, 10, 0, 0, 0, 0, -1))
        assert parse_at("now", base) == base and parse_at("+30m", base) == base + 1800
        assert parse_at("14:00", base) == base + 4 * 3600
        assert parse_at("2026-11-08 09:30", base) == base + 23.5 * 3600
        with tempfile.TemporaryDirectory() as d:
            clock, live = [base], set()

            def as_(holder, label):
                os.environ["DESKTAPE_HOLDER"], os.environ["DESKTAPE_LABEL"] = holder, label
                return BoxLock("user@box", d, alive=lambda p: p in live, now=lambda: clock[0])
            p1, p2, q = as_("P1", "proj-p"), as_("P2", "proj-p"), as_("Q", "proj-q")
            # exclusive-act D2: one holder, two processes (the other one's pid is made "live" by hand)
            os.environ["DESKTAPE_HOLDER"], os.environ["DESKTAPE_LABEL"] = "X", "proj-x"
            mk = lambda ex=False: BoxLock("user@ex", d, alive=lambda p: p in live, now=lambda: clock[0], exclusive=ex)
            sib = os.getpid() + 100000

            def as_sibling():
                rec = mk().read(); rec["pid"] = sib; mk()._write(rec); live.add(sib)
            e = mk(True)
            assert e.try_acquire("act sign-in") is None and e.read()["exclusive"] is True
            as_sibling()                                                    # the exclusive act runs in another process
            blk = mk().try_acquire("look")
            assert blk and blk["pid"] == sib and blk["holder"] == "X", blk  # the session's own look waits
            os.environ["DESKTAPE_HOLDER"] = "Y"
            assert mk().try_acquire("look")["holder"] == "X"                # another session waits too, as before
            os.environ["DESKTAPE_HOLDER"] = "X"
            live.discard(sib)
            assert mk().try_acquire("look") is None and "exclusive" not in mk().read()   # a dead pid never blocks
            as_sibling()                                                    # a plain command of the session runs
            assert mk(True).try_acquire("act sign-in")["pid"] == sib        # an exclusive one waits for it
            assert mk().try_acquire("look") is None                         # a plain one does not (as before)
            e = mk(True); live.discard(sib)
            assert e.try_acquire("act sign-in") is None; e.release()
            assert "exclusive" not in e.read() and e.read()["pid"] is None  # released: the lease stays, the flag goes
            e.unlock()
            # D3: limits, overlap, own extension, unbook
            assert "at most 4 h" in p1.book(base, 5 * 3600)[1]
            assert "in the past" in p1.book(base - 3600, 600)[1]
            assert "days ahead" in p1.book(base + 8 * 86400, 600)[1]
            b, why = p1.book(base + 3600, 2700, "suite")                       # 11:00–11:45
            assert why is None and b["label"] == "proj-p" and len(b["id"]) == 6, why
            assert "overlaps the booking of proj-p" in q.book(base + 3600 + 600, 1800)[1]
            assert q.book(base + 2 * 3600, 1800)[1] is None                    # 12:00–12:30, after it: fine
            b2, why = p2.book(base + 3600 + 2700, 900)                         # touches P's own: extended to 12:00
            assert why is None and b2["id"] == b["id"] and b2["until"] == base + 2 * 3600 and b2["note"] == "suite"
            assert len(p1.read_bookings()) == 2
            qid = next(x["id"] for x in q.read_bookings() if x["label"] == "proj-q")
            assert "belongs to proj-q" in p1.unbook(qid) and p1.unbook("nope").startswith("no booking")
            assert p1.unbook(qid, force=True) is None and len(p1.read_bookings()) == 1
            assert "with this project's booking" in p1.book(base + 5400, 4 * 3600)[1]   # 11:30–15:30 joins 11:00: 4.5 h
            # D2: the lock and the bookings
            clock[0] = base + 3600 + 60                                       # inside P's booking
            other = q.try_acquire("look")
            assert other and other.get("booking", {}).get("label") == "proj-p", other
            assert "booked by proj-p until" in describe_block(other) and "suite" in describe_block(other)
            assert p1.try_acquire("look") is None                             # the booking project gets it
            p1.release()
            assert p2.try_acquire("act x")["holder"] == "P1"                  # its own project's lease still counts
            clock[0] += LEASE + 1
            assert p2.try_acquire("act x") is None; p2.release(); p2.unlock()
            # rule 1: Q's running command is not interrupted; rule 3: P's booking beats Q's lease
            p1.unlock()
            p1._write_bookings([]); clock[0] = base
            assert q.try_acquire("run t") is None
            p1.book(base + 60, 1800)
            clock[0] = base + 120
            live.add(os.getpid())                                             # Q's run still running
            assert p1.try_acquire("look")["holder"] == "Q"
            live.clear(); q.release()                                         # Q ended: its lease
            assert q.try_acquire("look").get("booking")                        # Q kept out of P's booking
            assert p1.try_acquire("look") is None and p1.read()["holder"] == "P1"   # booking beats Q's lease
            # rule 5: a warning, not a refusal, shortly before another project's booking
            p1.unlock(); p1._write_bookings([]); clock[0] = base
            p1.book(base + 600, 600)
            seen = []

            class Grab(logging.Handler):
                def emit(self, rec):
                    seen.append(rec.getMessage())
            h = Grab(); logger.addHandler(h); logger.setLevel(logging.WARNING)
            try:
                q.acquire("look", wait=0)
            finally:
                logger.removeHandler(h); logger.setLevel(logging.CRITICAL)
            assert any("booked by proj-p from" in m and "in 10 min" in m for m in seen), seen
            q.release()
            # D4: the activity log
            acts = read_activity(d)
            assert [a["event"] for a in acts][:2] == ["book", "book"] and any(a["event"] == "unbook" and a["force"] for a in acts)
            # D5: the status JSON
            st = panel_status([("box", "user@box", {"label": "Test box", "note": "n"})], directory=d, now=base + 700,
                              alive=lambda p: False)
            t = st["targets"][0]
            assert t["label"] == "Test box" and t["booked_now"]["label"] == "proj-p" and t["lock"]["label"] == "proj-q"
            assert not t["lock"]["held"] and not t["lock"]["running"] and t["activity"][0]["event"] in ("book", "unbook")
            st = panel_status([("box", "user@box", {})], directory=d, now=base + 100, alive=lambda p: False)
            assert st["targets"][0]["lock"]["held"] and st["targets"][0]["booked_now"] is None   # Q's lease, before P
            # booking-handover D2: a booking unused for 5 min (fast-box-use D4) yields; its project's own use keeps it
            p1.unlock(); q.unlock(); p1._write_bookings([]); clock[0] = base
            pb, _ = p1.book(base, 3600)
            clock[0] = base + 240
            assert q.try_acquire("look").get("booking")                         # 4 min after its start: still P's
            assert p1.try_acquire("look") is None; p1.release(); p1.unlock()   # P uses it at +4 min
            clock[0] = base + 240 + BOOK_IDLE - 5
            assert q.try_acquire("look").get("booking")                         # unused 4:55: still P's
            clock[0] = base + 240 + BOOK_IDLE + 1
            assert q.try_acquire("look") is None and q.read()["holder"] == "Q"   # unused 5 min: yields to Q
            assert any(a["event"] == "yield" and a["owner"] == "proj-p" for a in read_activity(d))
            q.release()
            assert p1.try_acquire("look") is None                               # P is back: its booking beats Q's lease
            p1.release(); p1.unlock()
            # D3: a refused project is recorded on the booking, and the holder's next command is told
            clock[0] += 60
            seen = []
            h = Grab(); logger.addHandler(h); logger.setLevel(logging.WARNING)
            try:
                try:
                    q.acquire("look", wait=0); raise AssertionError("expected TargetBusy")
                except TargetBusy:
                    pass
                assert "proj-q" in booking_waiters(p1.read_bookings()[0], clock[0])
                p1.acquire("look", wait=0); p1.release(); p1.unlock()
            finally:
                logger.removeHandler(h); logger.setLevel(logging.CRITICAL)
            assert any("proj-q has been waiting" in m and "handover --to proj-q" in m for m in seen), seen
            # D1: a handover moves the booking in one write; D4: the only booking needs no id
            assert "belongs to proj-p" in q.handover(pb["id"], "proj-r")[1]
            assert "another project" in p1.handover(pb["id"], "proj-p")[1]
            assert p1.own_booking_id() == (pb["id"], None)
            hb, why = p1.handover(pb["id"], "proj-q")
            assert why is None and hb["label"] == "proj-q" and hb["handed_by"] == "proj-p" and not hb.get("waiting"), (hb, why)
            assert q.try_acquire("look") is None and p1.try_acquire("look").get("booking")   # Q in, P out
            q.release(); q.unlock()
            assert "has no booking" in p1.unbook(None) and q.unbook(None) is None and q.read_bookings() == []
            p1.book(base + 7200, 600); p1.book(base + 9000, 600)
            assert "has 2 bookings" in p1.unbook(None)
            # fast-box-use D4: a booking never used is removed 10 min after its start; a used one is not
            p1.unlock(); q.unlock(); p1._write_bookings([]); clock[0] = base
            ns, _ = p1.book(base, 3600, "never used")
            clock[0] = base + BOOK_NOSHOW - 5
            assert q.try_acquire("look") is None and any(b["id"] == ns["id"] for b in q.read_bookings())  # idle: yields
            q.release(); q.unlock()
            clock[0] = base + BOOK_NOSHOW + 1
            assert q.try_acquire("look") is None and not q.read_bookings()      # a no-show: gone
            assert any(a["event"] == "noshow" and a["id"] == ns["id"] and a["note"] == "never used" for a in read_activity(d))
            q.release(); q.unlock(); clock[0] = base
            us, _ = p1.book(base, 3600)
            assert p1.try_acquire("look") is None; p1.release(); p1.unlock()    # used at once
            clock[0] = base + BOOK_NOSHOW + 1
            assert q.try_acquire("look") is None and q.read_bookings()          # idle, so it yields, but it stays
            q.release(); q.unlock(); p1._write_bookings([])
            # booking-hold: refused while another session uses the target; once made, never yields nor lapses
            clock[0] = base
            assert q.try_acquire("look") is None
            assert "in use now" in (p1.book(base, 3600, "vm off", hold=True)[1] or ""), p1.read_bookings()
            q.release(); q.unlock()
            hb, why = p1.book(base, 3600, "vm off", hold=True)
            assert why is None and hb["hold"] and "hold; booking" in describe_booking(hb, base), (hb, why)
            clock[0] = base + BOOK_NOSHOW + BOOK_IDLE + 60
            assert (q.try_acquire("look") or {}).get("booking", {}).get("id") == hb["id"]   # unused, still holds
            assert q.read_bookings() and p1.try_acquire("look") is None                     # its own project may
            p1.release(); p1.unlock(); p1._write_bookings([])
        # D4: box_lock writes an end line, also when the command fails
        with tempfile.TemporaryDirectory() as d:
            os.environ["XDG_STATE_HOME"], os.environ["DESKTAPE_HOLDER"], os.environ["DESKTAPE_LABEL"] = d, "A", "proj-a"
            with box_lock("user@box", "look"):
                pass
            try:
                with box_lock("user@box", "act y"):
                    raise RuntimeError("boom")
            except RuntimeError:
                pass
            ends = [a for a in read_activity() if a["event"] == "end"]
            assert [e["command"] for e in ends] == ["look", "act y"] and ends[1]["error"] == "RuntimeError: boom", ends
            # agent-efficiency D4: a step that failed by its exit code leaves its error in the state, not an exception
            with box_lock("user@box", "act z") as lk:
                lk.status(state="failed", error="click: 'Allow once' not found (enabled)")
            with box_lock("user@box", "look"):
                pass              # the state is still "failed" from before: not this command's error
            ends = [a for a in read_activity() if a["event"] == "end"]
            assert ends[2]["error"] == "click: 'Allow once' not found (enabled)" and ends[3]["error"] is None, ends
            assert ends[0]["label"] == "proj-a" and ends[0]["seconds"] >= 0
            # trimming
            lk = BoxLock("user@box")
            global ACTIVITY_MAX, ACTIVITY_KEEP
            m0, k0 = ACTIVITY_MAX, ACTIVITY_KEEP
            ACTIVITY_MAX, ACTIVITY_KEEP = 2000, 5
            try:
                for i in range(40):
                    lk.log("end", command=f"look {i}")
                assert len(open(lk.activity_path).readlines()) <= 20
            finally:
                ACTIVITY_MAX, ACTIVITY_KEEP = m0, k0
            assert {n for n, _, _ in known_hosts({"targets": {}})} == {"user@box"}
        # D5: the Host check
        assert host_allowed("127.0.0.1:8765", LOOPBACK) and host_allowed("localhost:8765", LOOPBACK)
        assert host_allowed("[::1]:8765", LOOPBACK) and not host_allowed("evil.example:8765", LOOPBACK)
        assert not host_allowed(None, LOOPBACK) and host_allowed("anything", None)
        # D6: a grabber with a fake driver: frames while watched, then it stops and closes the connection
        FRAME_IDLE, FRAME_RETRY = 0.6, 0.1
        png = base64.b64encode(b"\x89PNG fake").decode()
        made, closed, calls, ended = [], [], [], set()

        class FakeCua:
            def __init__(self):
                self.last, self.labels = {}, set()
                made.append(self)

            def call(self, tool, args, timeout=None, secret=False):
                calls.append((tool, args))
                if tool != "get_desktop_state":
                    if args.get("session") in ended:
                        raise RuntimeError(f"{tool} failed: session has ended; tool call '{tool}' was rejected")
                    if args.get("x") == 99 and "delivery_mode" not in args:
                        raise RuntimeError("click failed: background_unavailable")
                    self.last = {}
                    return {}, "ok"
                if args["session"] in ended:
                    raise RuntimeError("get_desktop_state failed: session has ended")
                self.labels.add(args["session"])
                if len(calls) == 2:
                    raise RuntimeError("driver hiccup")
                self.last = {"content": [{"type": "text", "text": "desktop"}, {"type": "image", "data": png}]}
                return {}, "desktop"

            def close(self):
                closed.append(self); ended.update(self.labels)
        with tempfile.TemporaryDirectory() as d:
            g = FrameGrabber("user@box", d, connect=FakeCua)
            g.want(fps=20, size=99999)
            assert g.fps == FPS_RANGE[1] and g.size == SIZE_RANGE[1]
            g.want(fps=1, size=960)
            assert g.fps == FPS_RANGE[1] and g.size == SIZE_RANGE[1], "a grid's ask does not lower a zoomed view's"
            g.asks = [(a[0] - ASK_WINDOW - 1, *a[1:]) for a in g.asks]
            g.want(fps=1, size=960)
            assert (g.fps, g.size) == (1, 960), "an old ask expires"
            g.want(fps=20, size=99999)
            end = time.time() + 3
            while time.time() < end and len(calls) < 4:
                time.sleep(0.02)
            assert g.frame == b"\x89PNG fake" and g.at, (g.frame, calls)
            assert all(c[0] == "get_desktop_state" and c[1]["session"].startswith("desktape-panel-") for c in calls)
            assert len(made) >= 2 and closed, "a failed frame drops the connection and opens a new one"
            g.thread.join(3)
            assert not g.thread.is_alive() and len(closed) == len(made), "an idle grabber holds no connection"
            n0 = len(calls)
            g.want(fps=5)                                      # watched again: a new connection, a new label
            end = time.time() + 3
            while time.time() < end and g.at < time.time() - 0.1:
                time.sleep(0.02)
            assert "session has ended" not in (g.error or "") and len({c[1]["session"] for c in calls[n0:]}) == 1
            g.wanted = 0; g.thread.join(3)
            # panel-live D3: a stream that cannot start falls back to driver frames, and is not retried at once
            g2 = FrameGrabber("user@box", d, connect=FakeCua)
            g2.windows, g2.native, g2.fps = True, (1920, 1080), 10.0
            real = globals()["LiveStream"]
            globals()["LiveStream"] = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no ffmpeg on user@box"))
            try:
                assert g2._stream_step() is False and g2.stream_off_until > time.time() + STREAM_RETRY - 5
                assert g2._stream_step() is False and g2.stream is None
            finally:
                globals()["LiveStream"] = real
            # panel-bandwidth D1: the grid's rate is streamed too, at a whole-number rate of at least 1
            g2.stream_off_until, g2.fps = 0, 1.0
            made_streams = []
            globals()["LiveStream"] = lambda *a, **k: made_streams.append(a) or real(*a, start=False, **k)
            try:
                assert g2._stream_step() is False and made_streams and made_streams[0][1] == 1, made_streams
                g2._stop_stream()
            finally:
                globals()["LiveStream"] = real
            assert [stream_fps(f) for f in (0.2, 0.5, 1, 2.4, 10, 20)] == [1, 1, 1, 2, 10, 15]
            # panel-bandwidth D2: an unchanged screen's driver frames come less often, capped
            assert driver_gap(1, 0) == 1.0 and driver_gap(1, 1) == 2.0 and driver_gap(1, 5) == DRIVER_IDLE_MAX
            import struct, zlib
            def mkpng(rows, w=4):
                chunk = lambda k, d: struct.pack(">I", len(d)) + k + d + struct.pack(">I", zlib.crc32(k + d))
                return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, len(rows), 8, 2, 0, 0, 0))
                        + chunk(b"IDAT", zlib.compress(b"".join(b"\x00" + r for r in rows))) + chunk(b"IEND", b""))
            base = [bytes([y]) * 12 for y in range(100)]
            clock, page = base[:], base[:]
            clock[2] = clock[3] = b"\xff" * 12
            for y in range(20, 60):
                page[y] = b"\x07" * 12
            assert png_rows(mkpng(base)) == [b"\x00" + r for r in base] and png_rows(b"\xff\xd8jpeg") is None
            assert frame_same(png_rows(mkpng(base)), png_rows(mkpng(clock))), "a clock in the menu bar is no change"
            assert not frame_same(png_rows(mkpng(base)), png_rows(mkpng(page))) and not frame_same(None, base)
            assert driver_gap(5, 0) == 0.2 and driver_gap(5, 3) == 1.6 and driver_gap(0.2, 4) == 5.0, "never above the ask"
            # the handler: status JSON, a frame, a refused Host, an unknown target
            from http.server import ThreadingHTTPServer
            import urllib.request, urllib.error

            class FakeState:
                allowed, reach = LOOPBACK, {}
                grabbers = {"box": g}

                def rows(self):
                    return [("box", "user@box", {})]

                def grabber(self, name):
                    return self.grabbers.get(name)
            g.connect = FakeCua
            srv = ThreadingHTTPServer(("127.0.0.1", 0), panel_handler(FakeState()))
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base_url = f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                st = json.loads(urllib.request.urlopen(base_url + "/api/status").read())
                assert st["targets"][0]["name"] == "box", st
                r = urllib.request.urlopen(base_url + "/frame/box?fps=1&size=480")
                assert r.status == 200 and r.read() == b"\x89PNG fake" and float(r.headers["X-Frame-At"]) > 0
                r2 = urllib.request.urlopen(base_url + f"/frame/box?fps=1&size=480&since={r.headers['X-Frame-At']}")
                assert (r2.status == 204 and r2.read() == b"") or r2.headers["X-Frame-At"] != r.headers["X-Frame-At"], \
                    "the frame the page already has is not sent again (unless a newer one came in between)"
                assert b"desktape" in urllib.request.urlopen(base_url + "/").read()
                for path, hdr, code in (("/api/status", "evil.example", 403), ("/frame/nope", None, 404),
                                        ("/frame/box?fps=x", None, 400)):
                    req = urllib.request.Request(base_url + path, headers={"Host": hdr} if hdr else {})
                    try:
                        urllib.request.urlopen(req); raise AssertionError(f"expected {code} for {path}")
                    except urllib.error.HTTPError as e:
                        assert e.code == code, (path, e.code)
            finally:
                srv.shutdown(); srv.server_close()
        # panel-mac-click D1-D3: a click the driver refuses as "not in front" on a Mac goes through the input helper
        class MacDrv:
            mac, audit = True, io.StringIO()

            def call(self, tool, args, secret=False, timeout=None):
                if tool == "click":
                    raise RuntimeError(f"click failed: (1021, 437) is over Claude (pid 1, window 2), {NOT_IN_FRONT}"
                                       if args["x"] < 5000 else "click failed: something else")
                return {}, None

            def count_call(self, *a):
                pass

        class Helper:
            lines = []

            def alive(self):
                return True

            def send(self, line):
                self.lines.append(line)
        TARGET_OS["user@mac"] = "macos"
        real_front_at = globals()["mac_front_at"]
        globals()["mac_front_at"] = lambda h, x, y, audit=None: [{"app": "UserNotificationCenter", "pid": 9, "layer": 8,
                                                                  "window_id": 3}]
        with tempfile.TemporaryDirectory() as d:
            mg = FrameGrabber("user@mac", d, connect=MacDrv)
            mg.fresh, mg.frame, mg.frame_wh, mg.scale, mg.helpers = True, b"x", (2048, 1280), 2.0, False
            mg.pointer = Helper()
            grabber_act(mg, "click", {"x": 2042, "y": 874})
            assert Helper.lines == ["click 1021 437 left 1"], Helper.lines
            assert '"helper click"' in mg.inp.audit.getvalue() and '"why": "driver: not in front"' in mg.inp.audit.getvalue()
            assert '"app": "UserNotificationCenter"' in mg.inp.audit.getvalue(), "D5: the owner at the point is recorded"
            try:
                grabber_act(mg, "click", {"x": 6000, "y": 1}); raise AssertionError("another refusal must reach the page")
            except RuntimeError as e:
                assert "something else" in str(e) and len(Helper.lines) == 1, (e, Helper.lines)
            mg.pointer, mg.pointer_busy = None, True          # a helper that never comes up: the refusal, and a hint
            try:
                mac_helper_click(mg, {"x": 10, "y": 10}, RuntimeError(NOT_IN_FRONT), wait=0.3)
                raise AssertionError("expected the helper-starting refusal")
            except RuntimeError as e:
                assert "click again" in str(e), e
        globals()["mac_front_at"] = real_front_at
        TARGET_OS.pop("user@mac", None)
        # real-click-policy D1-D3a: a real click on macOS is aimed at one window, decided by the target's use
        sent_mac, here = [], {"top": []}
        real_fa, real_mi = globals()["mac_front_at"], globals()["mac_input"]
        globals()["mac_front_at"] = lambda h, x, y, audit=None: here["top"]
        globals()["mac_input"] = lambda h, *args, **kw: sent_mac.append(args) or "ok"
        try:
            TARGET_USE.clear(); TARGET_TIDY.clear()
            assert target_use("m@test") == "test"
            TARGET_TIDY["m@home"] = "minimize"
            assert target_use("m@home") == "personal", "tidy: minimize means a person's machine"
            claude = {"window_id": 7, "pid": 70, "title": "Claude", "app_name": "Claude"}
            here["top"] = [{"window_id": 7, "pid": 70, "app": "Claude", "layer": 0}]
            mac_real_click("m@test", claude, 100, 200)
            assert sent_mac == [("click", 100, 200)], sent_mac
            here["top"] = [{"window_id": 99, "pid": 5, "app": "UserNotificationCenter", "layer": 8}]
            try:
                mac_real_click("m@test", claude, 100, 200); raise AssertionError("a system prompt needs a person")
            except NeedsPerson as e:
                assert "panel click" in str(e) and len(sent_mac) == 1, e
            here["top"] = [{"window_id": 50, "pid": 6, "app": "Finder", "layer": 0}]
            try:
                mac_real_click("m@test", claude, 100, 200); raise AssertionError("another app's window")
            except AssertionError as e:
                assert "'Finder'" in str(e) and not isinstance(e, NeedsPerson) and len(sent_mac) == 1, e
            here["top"] = [{"window_id": 7, "pid": 70, "app": "Claude", "layer": 0}]
            try:
                mac_real_click("m@home", claude, 1, 2, label="me", bookings=[]); raise AssertionError("personal: no booking")
            except AssertionError as e:
                assert "book it first" in str(e) and len(sent_mac) == 1, e
            t_now = time.time()
            mac_real_click("m@home", claude, 1, 2, label="me", now=t_now,
                           bookings=[{"label": "me", "from": t_now - 5, "until": t_now + 60}])
            assert sent_mac[-1] == ("click", 1, 2), sent_mac
        finally:
            globals()["mac_front_at"], globals()["mac_input"] = real_fa, real_mi
            TARGET_USE.clear(); TARGET_TIDY.clear()
        # real-click-policy D3b: a grant in the target profile answers the one prompt it names, and nothing else
        mic = {"owner": "UserNotificationCenter", "text": "would like to access the microphone", "button": "Allow",
               "decision": "owner decision of 2026-11-28"}
        assert check_grants("t.yaml", "mac", [mic]) == [mic]
        for bad, why in (([{**mic, "decision": ""}], "exactly"), ([{"owner": "x", "text": "y" * 20, "button": "OK"}], "exactly"),
                         ([{**mic, "text": "microphone"}], "too short"),
                         ([{**mic, "text": "Claude would like to access"}], "own reach"), ({}, "not a list")):
            try:
                check_grants("t.yaml", "mac", bad); raise AssertionError(f"expected a refusal: {bad}")
            except ValueError as e:
                assert why in str(e), (why, e)
        assert agent_own_named("“Terminal” would like to access the microphone.") and \
            not agent_own_named("“meeting-engine” would like to access the microphone.")
        prompt = {"window_id": 99, "pid": 5, "app": "UserNotificationCenter", "layer": 8, "x": 800, "y": 300, "w": 300, "h": 200}
        screen = {"lines": [(960, 340, "“meeting-engine” would like to access the"), (960, 360, "microphone."),
                            (1000, 470, "Allow"), (900, 470, "Don’t Allow"), (100, 900, "Allow")], "top": [prompt]}
        sent_g, real_ocr = [], globals()["mac_screen_ocr"]
        globals()["mac_screen_ocr"] = lambda cua: screen["lines"]
        globals()["mac_front_at"] = lambda h, x, y, audit=None: (screen["top"] if 800 <= x <= 1100 and 300 <= y <= 500
                                                                  else [{"window_id": 7, "app": "Finder", "layer": 0}])

        def g_input(h, *args, **kw):
            sent_g.append(args)
            screen["top"] = [{"window_id": 7, "app": "Finder", "layer": 0}]      # the prompt closes on the click
            return "ok"
        globals()["mac_input"] = g_input

        class GCua:
            host, audit = "m@test", io.StringIO()
        try:
            TARGET_USE.clear(); TARGET_GRANTS.clear()
            try:
                mac_grant(GCua(), "Allow"); raise AssertionError("no grants: nothing may be clicked")
            except AssertionError as e:
                assert "lists no grant" in str(e) and not sent_g, e
            TARGET_GRANTS["m@test"] = [mic]
            got = mac_grant(GCua(), "Allow", dry_run=True)
            prompt["app"] = "Notification Center"            # measured: "Notification Centre", layer 21; US spelling too
            TARGET_GRANTS["m@test"] = [{**mic, "owner": "Notification Centre"}]
            assert mac_grant(GCua(), "Allow", dry_run=True)["owner"] == "Notification Center"
            prompt["app"] = "UserNotificationCenter"; TARGET_GRANTS["m@test"] = [mic]
            assert got["clicked"] is False and not sent_g, (got, sent_g)
            got = mac_grant(GCua(), "allow", wait=1)
            assert got["clicked"] and sent_g == [("click", 1000, 470)], (got, sent_g)
            line = [json.loads(l) for l in GCua.audit.getvalue().splitlines() if '"grant"' in l][-1]
            assert line["ok"] and line["args"]["decision"] == mic["decision"] and "meeting-engine" not in GCua.audit.getvalue()
            screen["top"] = [prompt]
            screen["lines"][0] = (960, 340, "“Terminal” would like to access the")
            try:
                mac_grant(GCua(), "Allow"); raise AssertionError("the agent's own program: a person's act")
            except NeedsPerson as e:
                assert "own reach" in str(e) and len(sent_g) == 1, e
            screen["lines"][0] = (960, 340, "“meeting-engine” would like to access your")
            screen["lines"][1] = (960, 360, "contacts.")
            try:
                mac_grant(GCua(), "Allow"); raise AssertionError("another prompt: no grant names it")
            except AssertionError as e:
                assert "match no grant" in str(e) and len(sent_g) == 1, e
            TARGET_USE["m@test"] = "personal"
            screen["lines"][1] = (960, 360, "microphone.")
            try:
                mac_grant(GCua(), "Allow"); raise AssertionError("personal: a person's act, even with a grant")
            except NeedsPerson as e:
                assert "use: personal" in str(e) and len(sent_g) == 1, e
            here["top"] = [prompt]                        # a step aimed at the prompt's own window still needs a grant
            globals()["mac_front_at"] = lambda h, x, y, audit=None: [prompt]
            try:
                mac_real_click("m@test2", {"window_id": 99, "pid": 5}, 1000, 470); raise AssertionError("prompt itself")
            except NeedsPerson as e:
                assert "desktape.py grant" in str(e) and len(sent_g) == 1, e
            # measured 2026-11-29, macOS 26.4: a full-screen dimming layer on top, the dialog under it, Claude behind
            TARGET_USE["m@test"] = "test"
            TARGET_GRANTS["m@test"] = [{**mic, "owner": "Notification Centre"}]
            dim = {"window_id": 98, "pid": 4, "app": "Notification Centre", "layer": 21, "x": 0, "y": 0, "w": 1920, "h": 1080}
            dialog = {"window_id": 97, "pid": 5, "app": "UserNotificationCenter", "layer": 8, "x": 830, "y": 211, "w": 260, "h": 208}
            behind = {"window_id": 7, "pid": 70, "app": "Claude", "layer": 0, "x": 0, "y": 30, "w": 1920, "h": 1050}
            assert prompt_box([dim, dialog, behind]) == (830, 211, 1090, 419) and prompt_box([dim]) == (0, 0, 1920, 1080)
            screen["lines"] = [(61, 15, "Claude"), (927, 336, "would like to access the"), (891, 351, "microphone."),
                               (1018, 389, "Allow"), (939, 319, "“meeting-engine”"), (978, 1059, "Ask Claude anything")]
            globals()["mac_front_at"] = lambda h, x, y, audit=None: [dim, dialog, behind]
            got = mac_grant(GCua(), "Allow", dry_run=True)
            assert got["owner"] == "Notification Centre" and (got["x"], got["y"]) == (1018, 389), got
            globals()["mac_input"] = lambda h, *a, **kw: (sent_g.append(a), screen.update(top=[dim, behind]))[0] and "ok"
            globals()["mac_front_at"] = lambda h, x, y, audit=None: screen["top"]
            screen["top"] = [dim, dialog, behind]           # measured: the dimming layer stays, only the dialog goes
            assert mac_grant(GCua(), "Allow", wait=1)["clicked"] and sent_g[-1] == ("click", 1018, 389), sent_g
            screen["top"] = [dim, dialog, behind]
            globals()["mac_input"] = lambda h, *a, **kw: "ok"     # a click that does not close the dialog
            try:
                mac_grant(GCua(), "Allow", wait=0.5); raise AssertionError("the dialog stayed: a failure")
            except AssertionError as e:
                assert "still there" in str(e), e
            screen["lines"][4] = (939, 319, "“Claude”")
            try:
                mac_grant(GCua(), "Allow", dry_run=True); raise AssertionError("Claude inside the dialog: a person's act")
            except NeedsPerson as e:
                assert "own reach" in str(e), e
        finally:
            globals()["mac_front_at"], globals()["mac_input"], globals()["mac_screen_ocr"] = real_fa, real_mi, real_ocr
            TARGET_USE.clear(); TARGET_GRANTS.clear()
        # panel-control: the input mapping, the lock, the idle release, the token and Origin checks
        assert control_call("click", {"x": 10.4, "y": 20})[:2] == ("click", {"x": 10, "y": 20, "button": "left", "count": 1})
        assert control_call("type", {"text": "árvíztűrő"})[2] is True
        assert control_call("hotkey", {"keys": ["ctrl", "s"]})[1] == {"keys": ["ctrl", "s"]}
        assert control_call("key", {"key": "Backspace"})[1] == {"key": "backspace"}
        for op, body in (("click", {"x": "a", "y": 1}), ("key", {"key": "rm -rf"}), ("hotkey", {"keys": ["x", "y"]}),
                         ("type", {"text": ""}), ("launch", {})):
            try:
                control_call(op, body); raise AssertionError(f"expected ValueError for {op} {body}")
            except ValueError:
                pass
        with tempfile.TemporaryDirectory() as d:
            os.environ["XDG_STATE_HOME"] = d
            os.environ["DESKTAPE_TARGETS"] = os.path.join(d, "targets.yaml")
            open(os.environ["DESKTAPE_TARGETS"], "w").write("targets:\n  box:\n    host: user@box\n    os: windows\n")
            st = PanelState("127.0.0.1", probe=False)
            st._rows = [("box", "user@box", {})]
            calls.clear(); ended.clear()
            g = st.grabbers["box"] = FrameGrabber("user@box", d, connect=FakeCua)
            os.environ["DESKTAPE_HOLDER"], os.environ["DESKTAPE_LABEL"] = "AGENT", "proj-a"
            agent = BoxLock("user@box")
            assert agent.try_acquire("look") is None                       # an agent holds the box
            g.want(fps=5)
            end = time.time() + 3
            while time.time() < end and not g.fresh:
                time.sleep(0.02)
            code, out = st.control("box", {"op": "click", "x": 5, "y": 6})
            assert code == 409 and "held by proj-a" in out["error"] and not st.controls, out
            agent.release(); agent.unlock()
            code, out = st.control("box", {"op": "click", "x": 5, "y": 6})  # the first click takes control
            assert code == 200 and out["on"] and BoxLock("user@box").read()["label"] == "panel", out
            sent = [c for c in calls if c[0] == "click"]
            assert sent[-1][1]["scope"] == "desktop" and sent[-1][1]["session"] == g.inp_session and sent[-1][1]["x"] == 5
            assert g.inp_session.startswith("desktape-panel-input-") and g.inp_session != g.session, "input: its own session"
            g.frame_wh = (1920, 1080)
            assert st.control("box", {"op": "click", "x": 480, "y": 270, "w": 960, "h": 540})[0] == 200
            assert [c[1] for c in calls if c[0] == "click"][-1]["x"] == 960, "a click on a smaller frame is rescaled"
            assert st.control("box", {"op": "click", "x": 99, "y": 1})[0] == 200
            assert [c[1].get("delivery_mode") for c in calls if c[0] == "click"][-2:] == [None, "foreground"]
            ended.add(g.inp_session); old_session = g.inp_session          # the driver ended the input session
            _r = st.control("box", {"op": "click", "x": 7, "y": 1}); assert _r[0] == 200, ("a new session, the click again", _r)
            assert g.inp_session != old_session and [c[1]["session"] for c in calls if c[0] == "click"][-1] == g.inp_session
            assert st.control("box", {"op": "key", "key": "nope"})[0] == 400
            other = agent.try_acquire("look")                                 # the agent is kept out now
            assert other and other["label"] == "panel" and "running as pid" in describe_lock(other), other
            st.controls["box"]["last"] -= CONTROL_IDLE + 1
            st.expire_controls()
            assert not st.controls and BoxLock("user@box").read() is None   # given back after the idle time
            assert g.inp is None, "the input connection and its driver session go with control"
            assert [a["event"] for a in read_activity() if a["event"].startswith("control")] == ["control-start", "control-end"]
            st.control("box", {"op": "start"}); st.control("box", {"op": "stop"})
            assert not st.controls and BoxLock("user@box").read() is None
            # panel-polish D3/D4: a lease is taken over and given back; a running command and a booking are not
            assert agent.try_acquire("act") is None
            agent.status(state="ok", strikes=1, step="act x")
            agent.release()                                                   # the agent's lease, no process
            code, out = st.control("box", {"op": "start"})
            assert code == 409 and out["block"]["kind"] == "held" and out["block"]["takeover"] is True, out
            assert not out["block"]["running"] and out["block"]["label"] == "proj-a", out
            code, out = st.control("box", {"op": "start", "takeover": True})
            cur = BoxLock("user@box").read()
            assert code == 200 and cur["label"] == "panel" and cur["took_from"]["holder"] == "AGENT", (out, cur)
            assert st.control("box", {"op": "click", "x": 5, "y": 6})[0] == 200
            assert BoxLock("user@box").read()["took_from"]["label"] == "proj-a", "a renewal keeps took_from"
            st.control("box", {"op": "stop"})
            back = BoxLock("user@box").read()
            assert back["holder"] == "AGENT" and back["strikes"] == 1 and back["until"] > time.time() + LEASE - 5 \
                and back["pid"] is None, back
            assert "control-takeover" in [a["event"] for a in read_activity()]
            assert agent.try_acquire("act y") is None                         # the agent's next command runs
            code, out = st.control("box", {"op": "start", "takeover": True})   # its command is running
            assert code == 409 and out["block"]["running"] and not out["block"]["takeover"], out
            agent.release(); agent.unlock()
            # focus-window-id: a lease taken over from the same label's dead session is not handed back on unlock
            own = BoxLock("user@box")
            own._write({"holder": own.holder, "label": own.label, "pid": None, "until": time.time() + 60,
                        "took_from": {"holder": "OLD", "label": own.label, "pid": None, "until": time.time() + 60}})
            assert own.unlock() is None and not own.read(), own.read()
            os.environ["DESKTAPE_LABEL"] = "proj-b"
            assert BoxLock("user@box").book(time.time(), 600)[0]
            code, out = st.control("box", {"op": "start", "takeover": True})
            assert code == 409 and out["block"]["kind"] == "booked" and out["block"]["label"] == "proj-b", out
            # panel-override D1: a person steps in during a booking: input flows, no lock is taken or renewed
            code, out = st.control("box", {"op": "start", "override": True})
            assert code == 200 and out["on"], (code, out)
            assert st.controls["box"].get("override") == "booked", st.controls["box"]
            assert BoxLock("user@box").read() is None, "overriding holds no lock"
            assert st.control("box", {"op": "click", "x": 5, "y": 6})[0] == 200
            assert not st.controls["box"].get("renewed"), "override renews nothing"
            assert [a.get("override") for a in read_activity() if a["event"] == "control-start"][-1] == "booked"
            st.control("box", {"op": "stop"})
            assert not st.controls and BoxLock("user@box").read() is None, "the end unlocks nothing it does not hold"
            code, out = st.control("box", {"op": "start"})
            assert code == 409 and out["override"] is True and out["block"]["kind"] == "booked", out
            os.remove(BoxLock("user@box").bookings_path)
            os.environ["DESKTAPE_LABEL"] = "proj-a"
            # panel-polish D2: a drag, rescaled like a click
            assert st.control("box", {"op": "drag", "from_x": 100, "from_y": 50, "to_x": 200, "to_y": 50,
                                      "duration_ms": 9000, "w": 960, "h": 540})[0] == 200
            dr = [c[1] for c in calls if c[0] == "drag"][-1]
            assert dr["from_x"] == 200 and dr["to_x"] == 400 and dr["duration_ms"] == 3000 and dr["scope"] == "desktop", dr
            # panel-live D1/D2: the driver's native size wins over the frame's; a move goes like a click
            g.native = (3840, 2160)
            assert st.control("box", {"op": "move", "x": 480, "y": 270, "w": 960, "h": 540})[0] == 200
            mv = [c[1] for c in calls if c[0] == "move_cursor"][-1]
            assert (mv["x"], mv["y"], mv["scope"], mv["session"]) == (1920, 1080, "desktop", g.inp_session), mv
            assert "move_cursor" in g.inp.summarize, "moves are counted, not logged one by one"
            assert [c for c in calls if c[0] == "set_agent_cursor_enabled"][-1][1]["enabled"] is False, "no agent cursor"
            renewed = st.controls["box"]["renewed"]
            st.control("box", {"op": "move", "x": 1, "y": 1, "w": 960, "h": 540})
            assert st.controls["box"]["renewed"] == renewed, "a move does not rewrite the lock every time"
            g.native = None
            st.control("box", {"op": "stop"})
            assert PanelState("0.0.0.0", probe=False).control("box", {"op": "start"})[0] == 403
            from http.server import ThreadingHTTPServer
            import urllib.request, urllib.error
            srv = ThreadingHTTPServer(("127.0.0.1", 0), panel_handler(st))
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            url = f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                page = urllib.request.urlopen(url + "/").read().decode()
                assert st.token in page and "__PANEL_TOKEN__" not in page
                assert 'addEventListener("paste"' in page and 'id="pastebox"' in page    # panel-paste
                post = lambda hdr: urllib.request.Request(url + "/control/box", data=b'{"op": "start"}', method="POST",
                                                          headers={"Content-Type": "application/json", **hdr})
                for hdr in ({}, {"X-Panel-Token": "wrong"}, {"X-Panel-Token": st.token, "Origin": "http://evil.example"}):
                    try:
                        urllib.request.urlopen(post(hdr)); raise AssertionError(f"expected 403 for {hdr}")
                    except urllib.error.HTTPError as e:
                        assert e.code == 403, (hdr, e.code)
                assert not st.controls
                r = urllib.request.urlopen(post({"X-Panel-Token": st.token, "Origin": url}))
                assert r.status == 200 and json.loads(r.read())["on"] and "box" in st.controls
                got = json.loads(urllib.request.urlopen(url + "/api/status").read())
                assert got["targets"][0]["control"] and got["started"], "the start time tells a page of a restarted panel"
            finally:
                st.control_stop("box", "selftest"); srv.shutdown(); srv.server_close()
            g.wanted = 0; g.kick.set(); g.thread.join(3)
    finally:
        FRAME_IDLE, FRAME_RETRY = idle0, retry0
        logger.setLevel(level)
        for k, v in env.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v

def selftest_click_offscreen():
    """click-offscreen: a web element below the window is scrolled to, background refused then foreground, and
    clicked; a native element is not scrolled; one that stays out fails with advice; a number gets a hint."""
    class Web:
        def __init__(self, y, web=True, moves=True):
            self.y, self.web, self.moves, self.sent, self.clicked = y, web, moves, [], False
        def call(self, tool, args, secret=False, timeout=None):
            self.sent.append((tool, dict(args)))
            if tool == "list_windows":
                return {"windows": [{"title": "Page", "pid": 7, "window_id": 1, "bounds": {"width": 800, "height": 600}}]}, ""
            if tool == "get_window_state":
                label = "Done" if self.clicked else "Low"
                return {"elements": [{"label": label, "role": "Button", "element_token": f"t{len(self.sent)}",
                                      "element_index": 1, "enabled": True, "in_web_content": self.web,
                                      "screenshot_frame": {"x": 10, "y": self.y, "w": 80, "h": 20}}],
                        "screenshot_width": 800, "screenshot_height": 600}, f'- [1] Button "{label}"'
            if tool == "scroll":
                if args.get("delivery_mode") != "foreground":
                    raise RuntimeError("scroll failed: background_unavailable")
                if self.moves:
                    self.y -= args["amount"] * 100 * (1 if args["direction"] == "down" else -1)
            if tool == "click":
                self.clicked = True
            return {}, "ok"
    level = logger.level
    logger.setLevel(logging.CRITICAL)
    try:
        w = Web(2600); r = Runner(w, "test"); r.focus("Page")
        r.step({"click": {"label": "Low", "role": "Button"}})
        scrolls = [a for t, a in w.sent if t == "scroll"]
        assert scrolls and scrolls[0].get("delivery_mode") is None and scrolls[1]["delivery_mode"] == "foreground", scrolls
        assert scrolls[1]["direction"] == "down" and 0 <= w.y < 600 and w.clicked, (scrolls, w.y)
        w = Web(2600, web=False); r = Runner(w, "test"); r.focus("Page")
        r.step({"click": {"label": "Low", "role": "Button"}})
        assert not [t for t, _ in w.sent if t == "scroll"] and w.clicked, w.sent
        w = Web(2600, moves=False); r = Runner(w, "test"); r.focus("Page")
        try:
            r.step({"click": {"label": "Low", "role": "Button"}}); raise AssertionError("expected the offscreen failure")
        except RuntimeError as e:
            assert "outside the window" in str(e) and "Tab onto it" in str(e) and not w.clicked, e
        w = Web(100); r = Runner(w, "test"); r.focus("Page")
        try:
            r.step(scalars("click", {"click": 106}, 106)[0]); raise AssertionError("expected not found")
        except RuntimeError as e:
            assert "indices like [106]" in str(e), e
    finally:
        logger.setLevel(level)


def selftest_run_level():
    """standard-user-daemon: `/rl highest` only for an elevated token (its High Mandatory Level SID); a standard
    account, or a failed `whoami`, gets no flag; the answer is asked once per host."""
    class T:
        def __init__(self, host, out, code=0):
            self.host, self.out, self.code, self.calls = host, out, code, 0
        def sh(self, cmd, check=False, input=None):
            self.calls += 1
            assert cmd == "whoami /groups", cmd
            return subprocess.CompletedProcess(cmd, self.code, self.out, "")
    admin = ("BUILTIN\\Administrators  Alias  S-1-5-32-544  Mandatory group, Enabled by default, Enabled group, Group owner\n"
             "Mandatory Label\\High Mandatory Level  Label  S-1-16-12288\n")
    user = ("BUILTIN\\Users  Alias  S-1-5-32-545  Mandatory group, Enabled by default, Enabled group\n"
            "Mandatory Label\\Medium Mandatory Level  Label  S-1-16-8192\n")
    level = logger.level
    logger.setLevel(logging.CRITICAL)
    saved = dict(RL)
    try:
        RL.clear()
        a = T("admin@rl-test", admin)
        assert rl_flag(a) == " /rl highest" and rl_flag(a) == " /rl highest" and a.calls == 1, a.calls
        u = T("user@rl-test", user)
        assert rl_flag(u) == "" and u.calls == 1
        f = T("broken@rl-test", "", code=1)
        assert rl_flag(f) == ""
    finally:
        RL.clear(); RL.update(saved)
        logger.setLevel(level)


def selftest_chrome_profile():
    """chrome-profile: the D1 order, ambiguity and bad folders refused, the start commands, the new window by diff."""
    profs = [{"dir": "Default", "name": "a", "chrome": "", "web": ["x@ex.org"], "mapped": []},
             {"dir": "Profile 1", "name": "b", "chrome": "x@ex.org", "web": ["x@ex.org"], "mapped": []},
             {"dir": "Profile 3", "name": "c", "chrome": "y@ex.org", "web": [], "mapped": []},
             {"dir": "Profile 4", "name": "d", "chrome": "y@ex.org", "web": ["z@ex.org"], "mapped": []}]
    assert chrome_pick("X@ex.org", profs, {}) == ("Profile 1", "its Chrome sign-in")      # Chrome sign-in before web
    assert chrome_pick("z@ex.org", profs, {}) == ("Profile 4", "its web sign-in")
    assert chrome_pick("y@ex.org", profs, {"y@ex.org": "Profile 3"})[0] == "Profile 3"     # the map decides
    assert chrome_pick("y@ex.org", profs, {}, given="Test Profile") == ("Test Profile", "--profile")
    for bad in (("y@ex.org", {}), ("w@ex.org", {})):
        try:
            chrome_pick(bad[0], profs, bad[1]); raise AssertionError(f"{bad[0]} picked")
        except ValueError as e:
            assert "chrome_profiles" in str(e), e
    for folder in ('a" & calc', "..", "a/b", " x"):
        try:
            chrome_pick("y@ex.org", profs, {}, given=folder); raise AssertionError(f"{folder!r} accepted")
        except ValueError:
            pass
    try:
        check_chrome_profiles("t.yaml", "box", {"y@ex.org": "a\\b"}); raise AssertionError("bad map accepted")
    except ValueError:
        pass
    assert check_chrome_profiles("t.yaml", "box", {"Y@ex.org": "Test Profile"}) == {"y@ex.org": "Test Profile"}
    class T:
        host, mac = "x@chrome-test", False
        def sh(self, cmd, check=False, input=None):
            return subprocess.CompletedProcess(cmd, 0, "", "")
    win = chrome_start_cmd(T(), "Profile 1", "https://example.com/a?b=1")
    assert '/it' in win and '--profile-directory=\\"Profile 1\\" --new-window https://example.com/a?b=1' in win, win
    T.mac = True
    assert chrome_start_cmd(T(), "Test Profile", None) == "open -na 'Google Chrome' --args '--profile-directory=Test Profile' --new-window"
    for url in ("javascript:alert(1)", "https://a/ b"):
        try:
            chrome_start_cmd(T(), "Default", url); raise AssertionError(f"{url} accepted")
        except ValueError:
            pass
    assert chrome_start_cmd(T(), "Default", "https://a/?x=1&y=%").endswith(" 'https://a/?x=1&y=%'")
    T.mac = False
    assert "q=from%3Ax%20y" in chrome_start_cmd(T(), "Default", "https://a/?q=from%3Ax%20y", ("OS", "Path"))
    for url, env in (("https://a/?x=1&calc", ()), ("https://a/%zz", ()), ("https://a/%4", ()),
                     ("https://a/%OS%", ()), ("https://a/%DEBUG%20", ("debug",)), ("https://a/%CE:~1%20", ("CE",))):
        try:
            chrome_start_cmd(T(), "Default", url, env); raise AssertionError(f"{url} accepted")
        except ValueError as e:
            assert not env or f"defines {env[0].upper()}" in str(e), e
    assert chrome_start_cmd(T(), "Default", "https://a/%DEBUG%20", ("OS",))
    b = lambda i, w, h: {"window_id": i, "bounds": {"width": w, "height": h}}
    assert chrome_new_window([b(1, 900, 900)], [b(1, 900, 900), b(2, 300, 80), b(3, 1200, 800)])["window_id"] == 3
    assert chrome_new_window([b(1, 9, 9)], [b(1, 9, 9)]) is None


def selftest_linux_target():
    """linux-target: AT-SPI lines in the Windows vocabulary (measured shapes), and a shared machine lock."""
    lines = {
        '- [13] push button "Back" (description "Press to go back, context menu to see history") '
        '[enabled=false actions=[doDefault,showContextMenu]]': '- [13] Button "Back" [enabled=false actions=[doDefault]]',
        '      - [14] scroll bar "" value="0.0" [actions=[]] (unlabelled scroll bar; 1st of 1 scroll bar in this window)':
            '      - [14] ScrollBar [value="0.0"]',
        '  - [6] menu "File" [actions=[click]] (closed menu, 5 items; click it to open)': '  - [6] MenuItem "File" [actions=[click]]',
        '- frame = "Claude Code"': '- Window "Claude Code"',
        '  - [1] panel "\ufffc\ufffc" [actions=[doDefault,showContextMenu]]': '  - [1] Group',
        '  - [17] image map "Search icon" [actions=[press,showContextMenu]]': '  - [17] ImageMap "Search icon" [actions=[press]]',
        '  - [18] entry "Address and search bar" [actions=[activate,showContextMenu]]':
            '  - [18] Edit "Address and search bar" [actions=[activate]]',
        '  - [5] push button "" (description "Reload this page") [actions=[press,showContextMenu]]':
            '  - [5] Button "Reload this page" [actions=[press]]',
    }
    for raw, want in lines.items():
        assert linux_line(raw) == want, (raw, linux_line(raw))
    assert linux_line('- [3] Button "Add" [actions=[invoke]]') == '- [3] Button "Add" [actions=[invoke]]'   # already Windows
    TARGET_OS["me@linux"] = "linux"            # D5: never a screen reader claimed; the desktop's name passed on
    argv, _ = Target("me@linux").mcp()
    assert "CUA_DRIVER_RS_A11Y_ADVERTISE_MODE=is_enabled_only" in argv[-1] and "XDG_CURRENT_DESKTOP" in argv[-1], argv
    assert argv[-1].endswith("exec ~/.local/bin/cua-driver mcp"), argv
    assert linux_other_window('- [0] Window "New Tab - Google Chrome - Me"', "Sign in | X - Google Chrome") == \
        "New Tab - Google Chrome - Me"
    assert linux_other_window('- [0] Window "New Tab - Google Chrome - Me"', "New Tab - Google Chrome") is None
    assert compact(linux_tree('- [15] push button "Reload" (description "Reload this page") '
                              '[actions=[press,showContextMenu]]')) == ['Button "Reload" (press)']
    e = linux_element({"role": "push button", "label": "\ufffc", "description": "Reload this page",
                       "actions": ["press", "showContextMenu"], "element_index": 15})
    assert (e["role"], e["label"], e["actions"]) == ("Button", "Reload this page", ["press"]), e
    assert select([e], "", label="Reload this page", role="Button") == [e]
    # D4: two targets with one `machine:` share one lock file and one booking list
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "targets.yaml")
        open(p, "w").write("targets:\n  vm: {host: vm.lan, machine: box}\n  vmhost: {host: vmhost.lan, os: linux, "
                           "machine: box, display: ':1'}\n  other: {host: o.lan}\n")
        try:
            load_targets(p)
            assert BoxLock("vm.lan", d).path == BoxLock("vmhost.lan", d).path != BoxLock("o.lan", d).path
            assert TARGET_SESSION["vmhost.lan"] == {"DISPLAY": ":1"}
            a = BoxLock("vm.lan", d)
            a.label = "proj-a"
            assert a.book(time.time(), 600)[0]
            b = BoxLock("vmhost.lan", d)
            assert [x["label"] for x in b.read_bookings()] == ["proj-a"], "the other target sees the booking"
            open(p, "w").write("targets:\n  w: {host: w.lan, os: windows, display: ':1'}\n")
            try:
                load_targets(p); raise AssertionError("display: on a Windows target is refused")
            except ValueError as e2:
                assert "only apply to a Linux target" in str(e2)
        finally:
            TARGET_MACHINE.clear(); TARGET_SESSION.clear()
    print("selftest linux-target: ok")


def selftest_win_home():
    """record-segments: a profile folder with "á" is read as UTF-8 (base64), and a cmd line names it by %USERPROFILE%."""
    home = "C:\\Users\\Kiss \u00c1d\u00e1m"
    class T(Target):
        def __init__(self, out):
            self.host, self.local, self.mac, self.out, self.cmds = "x@win-home-test", False, False, out, []
        def sh(self, cmd, check=False, input=None):
            self.cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, self.out if "powershell" in cmd else "C:\\Users\\Kiss \ufffdd\ufffdm\r\n", "")
    level = logger.level
    logger.setLevel(logging.CRITICAL)
    try:
        t = T(base64.b64encode(home.encode("utf-8")).decode() + "\r\n")
        assert win_home(t) == home, win_home(t)
        assert win_home(T("not base64 !")).startswith("C:\\Users\\Kiss "), "falls back to echo"
        HOMES.pop(t.host, None)
        assert t.cmd_path(home + "\\desktape\\rec\\x") == "%USERPROFILE%\\desktape\\rec\\x"
        assert t.cmd_path("C:\\rec\\x") == "C:\\rec\\x"          # ASCII: as written, home not asked
        assert t.cmd_path("C:\\Users\\Kiss \ufffdd\ufffdm\\AppData\\ff.exe") == "%USERPROFILE%\\AppData\\ff.exe"
    finally:
        HOMES.pop("x@win-home-test", None)
        logger.setLevel(level)


def selftest_browser_page():
    """chrome-page-text: a browser window whose first read has no page is read once more; another program once;
    doctor names a browser whose page stays empty."""
    class Drv:
        def __init__(self, app, title, pages):
            self.app, self.title, self.pages, self.reads = app, title, list(pages), 0
        def call(self, tool, args, secret=False, timeout=None):
            if tool == "list_windows":
                return {"windows": [{"title": self.title, "app_name": self.app, "pid": 3, "window_id": 9,
                                     "bounds": {"width": 900, "height": 700}}]}, ""
            if tool == "get_window_state":
                page = self.pages[min(self.reads, len(self.pages) - 1)]
                self.reads += 1
                tree = '- Window "x"\n  - [1] Edit "Address" [actions=[set_value]]' + \
                       ('\n  - [2] Document "page"\n    - [3] Button "Allow" [actions=[invoke]]' if page else "")
                return {"elements": [{"element_index": 1}]}, tree
            return {}, "ok"
    global BROWSER_REREAD
    level, wait = logger.level, BROWSER_REREAD
    logger.setLevel(logging.CRITICAL)
    BROWSER_REREAD = 0
    try:
        title = "Consent - Google Chrome"
        d = Drv("chrome.exe", title, [False, True]); r = Runner(d, "test"); r.focus(title); r.snapshot()
        assert read_page_again(r) and d.reads == 2 and has_page(r.tree), d.reads
        d = Drv("chrome.exe", title, [True]); r = Runner(d, "test"); r.focus(title); r.snapshot()
        assert not read_page_again(r) and d.reads == 1
        d = Drv("notepad.exe", "notes - Notepad", [False]); r = Runner(d, "test"); r.focus("notes - Notepad"); r.snapshot()
        assert not read_page_again(r) and d.reads == 1
        assert browser_window("", "Inbox - Microsoft Edge") and not browser_window("claude.exe", "Claude")
        rows = doctor_browsers("fake", Drv("chrome.exe", title, [False, False]))
        assert len(rows) == 1 and rows[0][0] is False and "CalculateNativeWinOcclusion" in rows[0][2], rows
        assert doctor_browsers("fake", Drv("chrome.exe", title, [False, True])) == []
        assert doctor_browsers("fake", Drv("claude.exe", "Claude", [False])) == []
    finally:
        BROWSER_REREAD = wait
        logger.setLevel(level)


def selftest_panel_audit():
    """panel-polish D7: frame calls are counted and written once a minute; failures and other tools as before."""
    import io
    c = Cua.__new__(Cua)
    c.audit, c.summarize = io.StringIO(), {"get_desktop_state"}
    t = 1000.0
    for i in range(121):                      # 0 … 60 s at 2 a second: the 121st call closes the minute
        c.count_call("get_desktop_state", t + i * 0.5, 100 + i)
    lines = [json.loads(l) for l in c.audit.getvalue().splitlines()]
    assert len(lines) == 1 and lines[0]["calls"] == 121 and lines[0]["ms_avg"] == 160, lines
    assert lines[0]["ms_max"] >= 220 and lines[0]["summary"].startswith("summary of"), lines
    c.flush_counts()
    assert len(c.audit.getvalue().splitlines()) == 1, "nothing left to flush after a minute's line"
    c.count_call("get_desktop_state", t + 200, 50); c.flush_counts()
    assert json.loads(c.audit.getvalue().splitlines()[-1])["calls"] == 1
    try:
        Runner(c, "test").step({"drag": {"from_x": 1}}); raise AssertionError("a tape must not drag")
    except ValueError as e:
        assert "unknown step 'drag'" in str(e), e
    try:
        Runner(c, "test").step({"move_cursor": {"x": 1, "y": 1}}); raise AssertionError("a tape must not move the pointer")
    except ValueError as e:
        assert "unknown step 'move_cursor'" in str(e), e
    # panel-live D5: keys as lines for desktape's own input helpers
    assert input_line("press_key", {"key": "backspace"}) == "keys 8"
    assert input_line("hotkey", {"keys": ["ctrl", "shift", "s"]}) == "keys 17,16,83"
    assert input_line("hotkey", {"keys": ["ctrl", "escape"]}) == "keys 17,27" and input_line("press_key", {"key": "f5"}) == "keys 116"
    assert input_line("type_text", {"text": "árvíz"}) == "text " + base64.b64encode("árvíz".encode()).decode()
    assert input_line("press_key", {"key": "delete"}, mac=True) == "key forwarddelete"
    assert input_line("hotkey", {"keys": ["cmd", "a"]}, mac=True) == "key cmd+a"
    assert input_line("press_key", {"key": "f5"}, mac=True) is None, "no F keys in the Mac helper: the driver sends it"
    src = open(WIN_INPUT_SRC, encoding="utf-8").read()
    assert src.isascii() and "SendInput" in src and "!= token" in src and "IPAddress.Loopback" in src
    # panel-live D3: MJPEG split on the markers; a coded FF is followed by 00, so FFD9 ends a frame
    a, b = b"\xff\xd8\x01\xff\x00\x02\xff\xd9", b"\xff\xd8\x03\xff\xd9"
    frames, rest = split_jpegs(b"junk" + a + b + b"\xff\xd8\x04")
    assert frames == [a, b] and rest == b"\xff\xd8\x04", (frames, rest)
    assert split_jpegs(b"no frame") == ([], b"")
    s = LiveStream("user@box", 10, 1280, lambda f: None, start=False)
    assert s.alive(s.t0 + STREAM_START + 1) and not s.alive(s.t0 + STREAM_TASK + 1), "the task's own time, then dead"
    s.started = True
    assert s.alive(s.t0 + 1) and not s.alive(s.t0 + STREAM_START + 1), "no first frame in time: dead"
    s.frames, s.last = 3, s.t0 + 20
    assert s.alive(s.t0 + 22) and not s.alive(s.t0 + 20 + STREAM_STALL + 1), "a silent stream is dead"
    s.stop(); assert not s.alive()
    # panel-bandwidth D4: the relay is sshd's own forward, ffmpeg there only where the sshd refuses it
    t0 = Target("user@box"); t0.ffmpeg = lambda: "ffmpeg.exe"; t0.mkdir = t0.put = lambda *a: None
    t0.sh = lambda c: (sent.append(c), subprocess.CompletedProcess(c, 0, "ended 7\n", ""))[1]
    sent = []
    real_target = globals()["Target"]; globals()["Target"] = lambda h: t0
    STREAM_SCRIPT_PUT.difference_update({"user@box", "user@old"})
    try:
        for host, relay in (("user@box", "-W"), ("user@old", "ffmpeg.exe")):
            if relay != "-W":
                FFMPEG_RELAY.add(host)
            s = LiveStream(host, 1, 960, lambda f: None, start=False, codec="h264"); s._start()
            assert relay in " ".join(s.relay) and ("-f nut" in " ".join(s.relay)) == (relay != "-W"), s.relay
        assert sum("EncodedCommand" in c for c in sent) == 2, "leftover captures ended once per host and panel run"
        assert "tcp://127.0.0.1:*?listen=1*" in base64.b64decode(sent[0].split()[-1]).decode("utf-16-le")
    finally:
        globals()["Target"] = real_target; FFMPEG_RELAY.discard("user@old")
        STREAM_SCRIPT_PUT.difference_update({"user@box", "user@old"})
    # panel-live D8: H.264 on the wire, decoded here; an H.264 stream with no frame makes the next one MJPEG
    ps1 = open(LIVE_PS1, encoding="utf-8").read()
    assert ps1.isascii() and "libx264" in ps1 and "zerolatency" in ps1 and "-maxrate" in ps1 and "$Codec" in ps1
    g = FrameGrabber("user@box", tempfile.gettempdir(), connect=lambda: None)
    g.fps, g.size, g.windows, g.native, g.codec = 10.0, 1920, True, (1920, 1080), "h264"
    g.stream = LiveStream("user@box", 10, 1920, lambda f: None, start=False, codec="h264"); g.stream.failed = True
    assert g._stream_step() is False and g.codec == "mjpeg" and g.stream_off_until == 0.0, "MJPEG next, at once"
    if shutil.which("ffmpeg"):          # the decoder's own flags, on a few frames made here
        src = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=s=320x240:r=10",
                              "-frames:v", "5", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
                              "-f", "nut", "-"], capture_output=True)
        if src.returncode == 0 and src.stdout:
            dec = subprocess.run(["ffmpeg", *STREAM_DECODE.split()], input=src.stdout, capture_output=True)
            assert len(split_jpegs(dec.stdout)[0]) == 5, (dec.returncode, dec.stderr[-300:])
    g, calls = FrameGrabber("user@box", tempfile.gettempdir(), connect=lambda: None), []
    def make(autostart):
        calls.append(autostart)
        if not autostart:
            raise RuntimeError("cua-driver connection closed: " + NO_DAEMON + " on the pipe")
        return "driver"
    assert g.open_driver(make, now=1000.0) == "driver" and calls == [False, True], "a gone daemon is started at once"
    for t in (1000.0 + 60, 1000.0 + REVIVE_EVERY - 1):
        try:
            g.open_driver(make, now=t); raise AssertionError("started again too soon")
        except RuntimeError as e:
            assert NO_DAEMON in str(e)
    assert g.open_driver(make, now=1000.0 + REVIVE_EVERY) == "driver", "and again after REVIVE_EVERY"
    try:
        g.open_driver(lambda a: (_ for _ in ()).throw(RuntimeError("ssh: connect timed out")), now=9e9)
        raise AssertionError("other errors are not a daemon start")
    except RuntimeError as e:
        assert "timed out" in str(e)
    ps = PanelState("127.0.0.1", probe=False)
    ps._rows = [("box", "user@old", {})]
    g1 = ps.grabber("box"); ps._rows = [("box", "user@new", {})]
    g2 = ps.grabber("box")
    assert g1.host == "user@old" and g2.host == "user@new" and g1 is not g2 and g1.wanted == 0.0, "a moved target follows"
    assert ps.grabber("box") is g2 and ps.grabber("nope") is None
    s = LiveStream("user@box", 10, 1280, lambda f: None, start=False); s.failed = True
    assert not s.alive(s.t0 + 1), "a capture task that failed is dead at once"


def selftest_knowledge():
    """os-knowledge: the base page first, then the user's pages; --where names the page not written yet."""
    import io
    with tempfile.TemporaryDirectory() as d:
        old = os.environ.get("DESKTAPE_KNOWLEDGE")
        os.environ["DESKTAPE_KNOWLEDGE"] = d
        try:
            open(os.path.join(d, "macos-claude.md"), "w").write("# Claude on my Mac\nmine\n")
            open(os.path.join(d, "macos.md"), "w").write("# my Mac\n")
            open(os.path.join(d, "windows-x.md"), "w").write("other OS\n")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cmd_knowledge(argparse.Namespace(for_os="macos", where=False, host=None, target=None))
            text = out.getvalue()
            assert text.index("base:") < text.index("macos.md -->") < text.index("macos-claude.md"), text[:300]
            assert "File dialogs" in text and "other OS" not in text
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cmd_knowledge(argparse.Namespace(for_os="windows", where=True, host=None, target=None))
            lines = out.getvalue().splitlines()
            assert lines[0].startswith("base: ") and lines[0].endswith("windows.md"), lines
            assert lines[1].endswith("windows-x.md") and "not written yet" in lines[2], lines
        finally:
            if old is None:
                os.environ.pop("DESKTAPE_KNOWLEDGE", None)
            else:
                os.environ["DESKTAPE_KNOWLEDGE"] = old
    for page in ("macos", "windows"):
        text = open(os.path.join(KNOWLEDGE, page + ".md"), encoding="utf-8").read()
        assert text.startswith("# ") and "knowledge --os" in text


def selftest_mac_file_dialog():
    """mac-file-dialog: keys only after the dialog is in front, OCR before each Return, Escape on a failed read."""
    class DC:
        host, mac, audit = "me@mac", True, None
        def __init__(self, ocr_after_type, ocr_after_go, closes=True):
            self.open, self.stage, self.closes = True, 0, closes
            self.ocr = {1: ocr_after_type, 2: ocr_after_go}
        def call(self, tool, args, **kw):
            if tool == "list_windows":
                return {"windows": [{"pid": 5, "window_id": 9, "title": "Add folders to this session", "is_on_screen": True,
                                     "bounds": {"x": 147, "y": 31, "width": 1626, "height": 958}}] if self.open else []}, ""
            return {}, ""
    keys, real = [], (globals()["mac_input"], globals()["mac_ocr"], Target.sh, Runner.check_front)
    real_front = globals()["mac_front"]
    def fake_input(host, *a, audit=None, secret=False, stdin=None):
        keys.append(a[1] if a[0] == "key" else f"type:{stdin}")
        if a[:2] == ("key", "return"):
            dc.stage += 1
            if dc.stage == 3 and dc.closes:     # the second Return opens
                dc.open = False
        if a[:2] == ("key", "escape"):
            dc.open = False
        if a[0] == "type":
            dc.stage = 1
        return "ok"
    try:
        globals()["mac_input"] = fake_input
        globals()["mac_ocr"] = lambda cua, w: dc.ocr.get(dc.stage, [])
        globals()["mac_front"] = lambda host, audit=None: {"window_id": 9, "pid": 5, "app": "Claude"}
        Target.sh = lambda self, cmd, check=False, input=None: subprocess.CompletedProcess(
            cmd, 0, "" if "missing" in cmd else "dir\n" if "-d" in cmd else "", "")
        Runner.check_front = lambda self, title: {"pid": 5, "window_id": 9}
        TARGET_OS["me@mac"] = "macos"
        arg = {"path": "/Users/me/Demo", "dialog": "Add folders to this session"}
        dc = DC(["839,356 /Users/me/Demo", "499,361 > Demo"], ["1001,81 -Demo", "1586,806 Open"])
        Runner(dc, "test").mac_open_file(arg)
        assert keys == ["cmd+shift+g", "cmd+a", "type:/Users/me/Demo", "return", "return"], keys
        keys.clear()                               # a path that does not exist: not a single key
        try:
            Runner(DC([], []), "test").mac_open_file({"path": "/Users/me/missing", "dialog": "Add folders to this session"})
            raise AssertionError("expected OutcomeFailed")
        except OutcomeFailed as e:
            assert "no such file or folder" in str(e) and keys == ["escape"], (e, keys)
        keys.clear()                               # the path never reached the field: no Return at all
        dc = DC(["499,361 > Demo", "503,48 Add folders to this session"], [])
        try:
            Runner(dc, "test").mac_open_file(arg); raise AssertionError("expected OutcomeFailed")
        except OutcomeFailed as e:
            assert "did not show" in str(e) and "Escape closed" in str(e), e
        assert "return" not in keys and keys[-1] == "escape", keys
        keys.clear()                               # it went somewhere else: no second Return
        dc = DC(["839,356 /Users/me/Demo"], ["974,80 Claude", "469,145 Projects"])
        try:
            Runner(dc, "test").mac_open_file(arg); raise AssertionError("expected OutcomeFailed")
        except OutcomeFailed as e:
            assert "does not show the folder 'Demo'" in str(e), e
        assert keys.count("return") == 1 and keys[-1] == "escape", keys
        globals()["mac_input"] = lambda host, *a, **kw: ('{"window_id": 2947, "pid": 7, "app": "Cua Driver", "alpha": 1.0}\n'
                                                       '{"window_id": 3096, "pid": 5, "app": "Claude", "alpha": 1.0}')
        assert real_front("me@mac")["window_id"] == 3096          # the agent cursor's window is not "in front"
    finally:
        globals()["mac_input"], globals()["mac_ocr"], Target.sh, Runner.check_front = real
        globals()["mac_front"] = real_front


def selftest_person_cursor():
    """person-cursor: one session label on every call, the agent cursor hidden, a glide to the centre first."""
    class PC:
        host, mac, audit, last = "me@mac", True, None, {}
        def __init__(self):
            self.sent, self.p = [], None
        def _rpc(self, method, params, timeout=None):
            self.sent.append((params["name"], params["arguments"]))
            return {"result": {"content": [{"type": "text", "text": "ok"}], "structuredContent": {}}}
    pc = PC(); pc.audit = open(os.devnull, "w")
    Cua.call(pc, "list_windows", {})
    assert pc.sent[-1] == ("list_windows", {}), pc.sent                      # no label: nothing added
    pc.call = lambda tool, args, **kw: Cua.call(pc, tool, args, **kw)
    Cua.hide_agent_cursor(pc)
    label = pc.session
    assert pc.sent[-1] == ("set_agent_cursor_enabled", {"enabled": False, "session": label}), pc.sent
    Cua.call(pc, "click", {"pid": 1, "window_id": 2, "element_token": "t"})
    assert pc.sent[-1][1]["session"] == label and label.startswith("desktape-")
    glides, real = [], globals()["pointer_glide"]
    try:
        globals()["pointer_glide"] = lambda host, x, y, ms: glides.append((x, y, ms))
        r = Runner(pc, "video"); r.cursor, r.glide_ms = "person", 450
        r.glide_to({"frame": {"x": 8.0, "y": 113.0, "w": 337.0, "h": 32.0}}, "click")
        assert glides == [(176.5, 129.0, 450)], glides
        def broken(*a):
            raise RuntimeError("no helper")
        globals()["pointer_glide"] = broken
        level = logger.level; logger.setLevel(logging.ERROR)
        r.glide_to({"frame": {"x": 0, "y": 0, "w": 2, "h": 2}}, "click")          # D2: a warning, never a failure
        r.glide_to({}, "click")
        logger.setLevel(level)
    finally:
        globals()["pointer_glide"] = real
    src = open(MAC_INPUT_SRC, encoding="utf-8").read()
    assert "mouseMoved" in src and "keyboardSetUnicodeString" in src and src.isascii()


def selftest_pairing():
    """target-pairing: LAN addresses only, the line, the profile round trip, removal by comment, unpair's refusal."""
    mac_if = ("lo0: flags\n\tinet 127.0.0.1 netmask 0xff000000\nen0: flags\n\tinet 172.20.1.50 netmask 0xffffff00\n"
              "en1: flags\n\tinet 10.0.0.12 netmask\nutun4: flags\n\tinet 100.101.7.9 --> 100.101.7.9\n"
              "en5: flags\n\tinet 203.0.113.5 netmask\nen6: flags\n\tinet 169.254.3.4 netmask\nen7: flags\n\tinet 8.8.4.4\n")
    # target-setup-guide: the VPN address (owner 2026-11-07) unless --no-vpn; never public, test-net or link-local
    assert lan_addresses(mac_if) == ["172.20.1.50", "10.0.0.12", "100.101.7.9"], lan_addresses(mac_if)
    assert lan_addresses(mac_if, vpn=False) == ["172.20.1.50", "10.0.0.12"]
    assert lan_addresses("2: eth0    inet 10.1.2.3/24 brd\n3: docker0    inet 172.17.0.1/16\n"
                         "4: br-5f7    inet 172.18.0.1/16\n5: tailscale0    inet 100.104.1.2/32") == ["10.1.2.3", "100.104.1.2"]
    ok_line = 'from="10.0.0.12,100.101.7.9",' + PAIR_OPTS + " ssh-ed25519 " + \
        base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519" + b"\x00" * 36).decode() + " desktape-pair-box3@mini"
    assert check_pair_line(ok_line)[0] == ["10.0.0.12", "100.101.7.9"]
    try:
        check_pair_line(ok_line.replace("100.101.7.9", "8.8.8.8")); raise AssertionError("a public address was accepted")
    except ValueError as e:
        assert "not a local-network or VPN address" in str(e), e
    assert lan_addresses("   IPv4 Address. . . . . . . . . . . : 172.20.1.50\n") == ["172.20.1.50"]
    line = pair_line("ssh-ed25519 AAAAC3Nza key-comment\n", ["172.20.1.50", "10.0.0.12"], "desktape-pair-box1@mini")
    assert line == ('from="172.20.1.50,10.0.0.12",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty '
                    'ssh-ed25519 AAAAC3Nza desktape-pair-box1@mini'), line
    for bad in (lambda: pair_line("ssh-rsa AAAA x", ["10.0.0.1"], "c"), lambda: pair_line("ssh-ed25519 AAAA x", [], "c"),
                lambda: pair_key("../x")):
        try:
            bad(); raise AssertionError("expected ValueError")
        except ValueError:
            pass
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "targets.yaml")
        open(path, "w").write("default: hand\ntargets:\n  hand: {host: h.lan}\n")
        assert write_profile(path, "box1", {"host": "box1.local", "os": "windows", "paired": "2026-10-25 10:00"})
        assert not write_profile(path, "box1", {"host": "other"})                          # an existing one is left
        cfg = load_targets(path)
        assert cfg["targets"]["box1"]["host"] == "box1.local" and cfg["default"] == "hand" and os.path.exists(path + ".bak")
        try:
            os.environ["DESKTAPE_TARGETS"], old = path, os.environ.get("DESKTAPE_TARGETS")
            cmd_unpair(argparse.Namespace(name="hand", local_only=False)); raise AssertionError("expected ValueError")
        except ValueError as e:
            assert "not made by `pair`" in str(e), e                                        # a hand-made target stays
        finally:
            if old is None:
                os.environ.pop("DESKTAPE_TARGETS", None)
            else:
                os.environ["DESKTAPE_TARGETS"] = old
        assert remove_profile(path, "box1") and "box1" not in load_targets(path)["targets"]
        # the macOS/Linux removal, run for real on a scratch home: only the line with that exact comment goes
        if os.name != "nt":
            os.makedirs(os.path.join(d, ".ssh"))
            ak = os.path.join(d, ".ssh", "authorized_keys")
            open(ak, "w").write("ssh-ed25519 AAA1 me@laptop\nfrom=\"10.0.0.1\" ssh-ed25519 AAA2 desktape-pair-box1@mini\n"
                                "ssh-ed25519 AAA3 desktape-pair-box1@mini-other\n")
            out = subprocess.run(["sh", "-c", remove_line_cmd("macos", "desktape-pair-box1@mini")], capture_output=True,
                                 text=True, env={**os.environ, "HOME": d}).stdout
            assert "left 0" in out and open(ak).read() == "ssh-ed25519 AAA1 me@laptop\nssh-ed25519 AAA3 desktape-pair-box1@mini-other\n", (out, open(ak).read())
    assert "EncodedCommand" in remove_line_cmd("windows", "desktape-pair-box1@mini")
    wps = base64.b64decode(remove_line_cmd("windows", "desktape-pair-box1@mini").split()[-1]).decode("utf-16-le")
    assert "administrators_authorized_keys" in wps and ".ssh\\authorized_keys" in wps and "removed " in wps, wps
    # target-setup-guide D3: pairing before the address is known, then with it; the same key and line
    import io
    with tempfile.TemporaryDirectory() as d:
        real_key, old = globals()["pair_key"], os.environ.get("DESKTAPE_TARGETS")
        globals()["pair_key"] = lambda name: os.path.join(d, f"desktape_{name}_ed25519")
        os.environ["DESKTAPE_TARGETS"] = os.path.join(d, "targets.yaml")
        open(os.environ["DESKTAPE_TARGETS"], "w").write("targets: {}\n")
        ns = dict(name="box3", accept=None, check=False, user=None, os="windows", label=None, from_addr="10.0.0.12",
                  no_vpn=False)
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cmd_pair(argparse.Namespace(host=None, **ns))
            first = out.getvalue()
            assert GUIDE_URL in first and "Állítsd be ezt a gépet" in first and "box3" not in load_targets()["targets"], first
            # target-installer D2: the quick way names this release's tag and the controller copy's SHA-256
            ver = plugin_version()
            win = setup_command("windows", "from=x")
            assert f"/v{ver}/windows/setup-target.ps1" in win and file_sha256("windows/setup-target.ps1") in win, win
            assert "-Pair " + base64.b64encode(b"from=x").decode() in win and '"' not in win.split("-Pair")[1], win
            mac = setup_command("macos", "from=x")
            assert file_sha256("macos/cua-setup.sh") in mac and "shasum -a 256 -c -" in mac and "| sh " not in mac and "| bash" not in mac, mac
            real = next(l for l in first.splitlines() if l.startswith("from="))
            assert setup_command("windows", real) in first and "-DryRun" in first, first
            for rel in ("windows/setup-target.ps1", "macos/setup-target.sh", "macos/cua-setup.sh"):
                assert open(os.path.join(HERE, rel), "rb").read().isascii(), rel
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cmd_pair(argparse.Namespace(host="10.0.0.23", **{**ns, "user": "demo"}))
            line1 = next(l for l in first.splitlines() if l.startswith("from="))
            assert line1 in out.getvalue() and load_targets()["targets"]["box3"]["host"] == "10.0.0.23", out.getvalue()
        finally:
            globals()["pair_key"] = real_key
            if old is None:
                os.environ.pop("DESKTAPE_TARGETS", None)
            else:
                os.environ["DESKTAPE_TARGETS"] = old


def selftest_record():
    """screen-record: start, stop on the stop file, download, delete the target's copy, the summary."""
    calls, cmds, real = [], [], (globals()["Cua"], Target.get, Target.sh, Target.home, Target.ffmpeg)
    class FakeCua:
        mac = True
        def __init__(self, host, audit_path):
            pass
        def call(self, tool, args, **kw):
            calls.append((tool, args))
            if tool == "start_recording":    # the take ends while it records
                open(stop, "w").close()
            return {}, ""
        def close(self):
            pass
    TARGET_OS["rec@mac"] = "macos"
    globals()["Cua"] = FakeCua
    Target.get = lambda self, rel, local: open(local, "wb").write(b"mp4")
    Target.sh = lambda self, cmd, check=False, input=None: cmds.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", "")
    Target.home = lambda self: "/Users/me"
    Target.ffmpeg = lambda self: FFMPEG_MAC
    real_size, Target.size = Target.size, lambda self, path: MIN_VIDEO_BYTES
    level = logger.level; logger.setLevel(logging.CRITICAL)
    try:
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(open(os.devnull, "w")):
            stop = os.path.join(d, "stop")
            globals()["RUNS"], runs = d, globals()["RUNS"]
            try:
                assert cmd_record(argparse.Namespace(host="rec@mac", seconds=5, until_file=stop, name="mac")) == 0
                summary = json.load(open(glob_one(d, "summary.json")))
            finally:
                globals()["RUNS"] = runs
        assert [c[0] for c in calls] == ["start_recording", "stop_recording"], calls
        assert calls[0][1]["output_dir"].startswith("/Users/me/desktape/rec/") and calls[0][1]["record_video"] is True
        assert calls[0][1]["output_dir"].endswith("/seg-001"), calls[0][1]
        assert summary["stopped_by"] == "stop file" and summary["bytes"] == 3 and summary["recording_started_at"].endswith("Z")
        assert summary["ok"] is True and "error" not in summary, summary
        assert len(summary["segments"]) == 1 and summary["gaps"] == [], summary
        assert any("-f concat -i parts.txt -c copy recording.mp4" in c and "seg-001/recording.mp4" in c for c in cmds), cmds
        assert cmds and cmds[-1].startswith('rm -rf "$HOME/desktape/rec/'), cmds          # no copy stays on the target
        # record-segments: a recorder that stops growing is followed by a new segment; the gap is in the summary,
        # and the exit is 1 (the take has a hole) unless on_dead is alert
        calls.clear()
        Target.size = lambda self, path: MIN_VIDEO_BYTES + 100
        os.environ["DESKTAPE_LIVENESS_EVERY"] = "0.3"
        try:
            with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(open(os.devnull, "w")):
                stop = os.path.join(d, "never")                # FakeCua writes it: point it elsewhere
                globals()["RUNS"], runs = d, globals()["RUNS"]
                try:
                    stop_file = os.path.join(d, "stop")
                    assert cmd_record(argparse.Namespace(host="rec@mac", seconds=2, until_file=stop_file, name="mac",
                                                         on_dead="fail")) == 1
                    summary = json.load(open(glob_one(d, "summary.json")))
                finally:
                    globals()["RUNS"] = runs
            assert summary["stopped_by"] == "time limit" and summary["seconds"] >= 2, summary
            assert len(summary["segments"]) >= 2 and summary["gaps"], summary
            assert summary["gaps"][0]["why"].startswith("the recorder stopped: recording stopped growing"), summary
            assert summary["segments"][0]["ended_by"].startswith("recording stopped growing"), summary
            tools = [c[0] for c in calls]
            assert tools[:4] == ["start_recording", "stop_recording", "start_recording", "stop_recording"], tools
            assert tools.count("start_recording") == tools.count("stop_recording"), tools
            assert summary["ok"] is False and "gap" in summary["error"], summary
        finally:
            os.environ.pop("DESKTAPE_LIVENESS_EVERY", None)
        # record-fail-loud: the driver daemon crashes two seconds in (measured 2026-11-24): the closed connection is
        # seen at once, a new one is opened, the 48-byte first segment is left out, the gap named, the exit is 1
        for revive_ok in (True, False):
            calls.clear()
            state = {"alive": True, "revived": 0}
            class DyingCua(FakeCua):
                def call(self, tool, args, **kw):
                    calls.append((tool, args))
                    if tool == "start_recording" and not state["revived"]:
                        state["alive"] = False          # the daemon exits right after it started recording
                    return {}, ""
                def alive(self):
                    return state["alive"]
                def revive(self):
                    if not revive_ok:
                        raise RuntimeError("no Cua Driver daemon listening")
                    state["alive"], state["revived"] = True, state["revived"] + 1
            globals()["Cua"] = DyingCua
            Target.size = lambda self, path: 48 if "seg-001" in path else MIN_VIDEO_BYTES * 10
            with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(open(os.devnull, "w")), \
                    contextlib.redirect_stderr(open(os.devnull, "w")):
                globals()["RUNS"], runs = d, globals()["RUNS"]
                try:
                    rc = cmd_record(argparse.Namespace(host="rec@mac", seconds=1, until_file=None, name="mac"))
                    summary = json.load(open(glob_one(d, "summary.json")))
                finally:
                    globals()["RUNS"] = runs
            assert rc == 1 and summary["ok"] is False, summary
            assert summary["segments"][0]["ended_by"] == GONE, summary
            if revive_ok:
                tools = [c[0] for c in calls]
                assert tools == ["start_recording", "start_recording", "stop_recording"], tools   # no stop on a dead pipe
                assert summary["segments"][0]["bytes"] == 48 and summary["video"], summary
                assert summary["gaps"][0]["why"] == f"segment 1 has no video (48 bytes): {GONE}", summary
                assert summary["error"].startswith("the recording has 1 gap(s)"), summary
            else:
                assert "no new connection" in summary["error"] and summary["video"] is None, summary
                assert summary["error"].count("no segment") == 0, summary      # the first reason is kept
        # record-fail-loud (measured 2026-12-03): the lost connection left seg-001 at 20 MB with no moov atom, the
        # concat failed on it, and the cleanup deleted the good segments. Now the probe leaves it out; when the join
        # fails anyway, the segments come down, and the target's folder goes only when every one came
        Target.size = lambda self, path: 20_000_000 if "seg-001" in path else MIN_VIDEO_BYTES * 10
        for case in ("unreadable", "join fails", "download fails"):
            calls.clear(); cmds.clear()
            state = {"alive": True, "revived": 0}
            class LostCua(FakeCua):
                def call(self, tool, args, **kw):
                    calls.append((tool, args))
                    if tool == "start_recording" and not state["revived"]:
                        state["alive"] = False
                    return {}, ""
                def alive(self):
                    return state["alive"]
                def revive(self):
                    state["alive"], state["revived"] = True, state["revived"] + 1
            globals()["Cua"] = LostCua
            def sh(self, cmd, check=False, input=None, case=case):
                cmds.append(cmd)
                if "probe" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, "probe 001 bad\nprobe 002 ok\n", "")
                fail = "-f concat" in cmd and case != "unreadable"
                return subprocess.CompletedProcess(cmd, 1 if fail else 0, "", "concat failed" if fail else "")
            def get(self, rel, local, case=case):
                if case == "download fails" and "seg-002" in rel:
                    raise subprocess.CalledProcessError(1, "scp")
                open(local, "wb").write(b"mp4")
            Target.sh, Target.get = sh, get
            with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(open(os.devnull, "w")), \
                    contextlib.redirect_stderr(open(os.devnull, "w")):
                globals()["RUNS"], runs = d, globals()["RUNS"]
                try:
                    rc = cmd_record(argparse.Namespace(host="rec@mac", seconds=1, until_file=None, name="mac"))
                    summary = json.load(open(glob_one(d, "summary.json")))
                finally:
                    globals()["RUNS"] = runs
            names = [os.path.basename(f) for f in summary.get("segment_files", [])]
            removed = any(c.startswith("rm -rf") for c in cmds)
            assert rc == 1 and summary["segments"][0]["unreadable"], (case, summary)
            if case == "unreadable":
                concat = next(c for c in cmds if "-f concat" in c)
                assert "seg-002" in concat and "seg-001" not in concat, concat
                assert summary["video"] and names == ["seg-001.unreadable.mp4"] and removed, (case, summary, cmds)
                assert summary["gaps"][0]["why"].startswith("segment 1 cannot be read (20000000 bytes"), summary
                assert summary["recorded_seconds"] == round(summary["segments"][1]["end"] - summary["segments"][1]["start"], 1), summary
            elif case == "join fails":
                assert summary["video"] is None and "concat failed" in summary["error"], summary
                assert names == ["seg-001.unreadable.mp4", "seg-002.mp4"] and removed, (case, summary)
                assert "kept_on_target" not in summary, summary
            else:
                assert names == ["seg-001.unreadable.mp4"] and not removed, (case, summary, cmds)
                assert summary["kept_on_target"].startswith("/Users/me/desktape/rec/"), summary
                assert "stays on the target" in summary["error"] or "concat failed" in summary["error"], summary
        Target.sh = lambda self, cmd, check=False, input=None: cmds.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", "")
        Target.get = lambda self, rel, local: open(local, "wb").write(b"mp4")
        globals()["Cua"] = FakeCua
        Target.size = lambda self, path: MIN_VIDEO_BYTES
        # a call on a closed connection is audited, and surfaces as DriverGone
        c = object.__new__(real[0])
        c.audit, c.mac, c.host = io.StringIO(), False, "rec@win"
        def closed(method, params, timeout=None):
            raise BrokenPipeError(32, "Broken pipe")
        c._rpc = closed
        try:
            c.call("stop_recording", {})
            raise AssertionError("a call on a closed pipe passed")
        except DriverGone as e:
            assert "connection closed" in str(e), e
        line = json.loads(c.audit.getvalue())
        assert line["tool"] == "stop_recording" and line["ok"] is False and "Broken pipe" in line["error"], line
        # a full segment is ended and the next started; the joined video's clock skips the gaps
        clock = [0.0]
        sizes = iter(range(MIN_VIDEO_BYTES, 10 ** 7, 1000))
        Target.size = lambda self, path: next(sizes)
        class C:
            def call(self, tool, args, **kw):
                calls.append((tool, args)); return {}, ""
        sg = Segments(C(), Target("rec@mac"), "/r", length=10, every=100, clock=lambda: clock[0])
        sg.start(); clock[0] = 9; sg.tick(); assert len(sg.parts) == 1
        clock[0] = 10.5; sg.tick(); assert len(sg.parts) == 2 and sg.parts[0]["end"] == 10.5
        sg.parts[1]["start"] = 12.0                          # the next start took 1.5 s
        clock[0] = 20; sg.stop()
        assert sg.video_time(5) == 5 and sg.video_time(11) == 10.5 and sg.video_time(13) == 11.5, sg.parts
        assert sg.gaps() == [{"from": 10.5, "to": 12.0, "seconds": 1.5, "why": "between two segments"}], sg.gaps()
        sg.join(); assert sg.recorded() == 18.5, sg.summary()
        # ffmpeg is required: without it `record` stops before the driver is asked to record
        calls.clear()
        Target.ffmpeg = lambda self: None
        try:
            cmd_record(argparse.Namespace(host="rec@mac", seconds=5, until_file=None, name="mac"))
            raise AssertionError("record started without ffmpeg")
        except RuntimeError as e:
            assert "ffmpeg is missing on rec@mac" in str(e) and "brew install ffmpeg-full" in str(e), e
        assert calls == [], calls
    finally:
        globals()["Cua"], Target.get, Target.sh, Target.home, Target.ffmpeg = real
        Target.size = real_size
        logger.setLevel(level)


def glob_one(root, name):
    """The one file called `name` under `root` (for the selftest)."""
    return next(os.path.join(p, name) for p, _, fs in os.walk(root) if name in fs)


def selftest_tidy():
    """scene-tidy: keep, minimise and close; the guards; a program that asks stops the step unanswered."""
    class TidyCua:
        host, audit = "me@mac", None
        def __init__(self, mac, wins, asks=()):
            self.mac, self.wins, self.asks, self.keys = mac, wins, set(asks), []
        def call(self, tool, args, secret=False, timeout=None):
            if tool == "list_windows":
                return {"windows": [dict(w) for w in self.wins]}, ""
            if tool == "bring_to_front":            # it comes to the top
                top = max((w.get("z_index") or 0) for w in self.wins) + 1
                for w in self.wins:
                    if w["window_id"] == args["window_id"]:
                        w["z_index"] = top
                return {"observed": {"frontmost_ordinary_window_id": args["window_id"]}}, ""
            if tool == "hotkey":
                keys = tuple(args["keys"])
                self.keys.append((args["pid"], keys))
                if keys in (("cmd", "m"), ("win", "down")):
                    for w in self.wins:
                        if w["window_id"] == args["window_id"]:
                            w.update({"is_on_screen": False} if self.mac else {"minimized": True})
                elif args["pid"] not in self.asks:      # it closes: the window (Windows) or the program (macOS)
                    self.wins = [w for w in self.wins if not (w["pid"] == args["pid"] and
                                 (self.mac or w["window_id"] == args["window_id"]))]
                return {}, ""
            if tool == "get_window_state" and args.get("window_id") in (40, 41):    # a macOS permission prompt
                return {"elements": [{"label": "Open System Settings", "role": "Button", "element_token": "t"}]}, ""
            if tool == "click" and args.get("window_id") in (40, 41):              # it closes on its button
                self.wins = [w for w in self.wins if w["window_id"] != args["window_id"]]
                self.keys.append((args["pid"], ("click",)))
                return {}, ""
            if tool == "get_window_state":
                return {}, ('- Window "Doc"\n  - [1] Window "Do you want to keep this document?"\n'
                            '    - [2] Button "Don\'t Save" [actions=[press]]\n    - [3] Button "Save" [actions=[press]]')
            return {}, ""
    w = lambda pid, wid, app, title, on=True, mini=None: {"pid": pid, "window_id": wid, "app_name": app, "title": title,
        "is_on_screen": on, "minimized": mini, "z_index": wid, "bounds": {"x": 0, "y": 0, "width": 10, "height": 10}}
    real, real_cmd, level = globals()["driver_pids"], globals()["process_cmdline"], logger.level
    real_perm, real_ocr, real_sleep = globals()["mac_permissions_granted"], globals()["mac_ocr"], time.sleep
    logger.setLevel(logging.ERROR)                             # the "left as they are" warnings are expected
    try:
        globals()["mac_permissions_granted"] = lambda host: {"Accessibility": False, "Screen Recording": True}
        globals()["mac_ocr"] = lambda cua, w: ['1049,343 "CuaDriver" would like to record this computer\'s']
        globals()["driver_pids"] = lambda host: set()
        globals()["process_cmdline"] = lambda host, pid: {6: "login -pf me", 61: "-zsh"}.get(pid, "")
        mac = TidyCua(True, [w(1, 10, "Claude", "Claude"), w(2, 20, "Notes", "Notes"), w(2, 21, "Notes", "Shopping"),
                             w(3, 30, "Finder", "Desktop"), w(4, 40, "universalAccessAuthWarn", "Screen Recording"),
                             w(5, 50, "Cua Driver", ""), w(6, 60, "Terminal", "agent session"), w(6, 61, "Terminal", "htop"),
                             w(7, 70, "Preview", "a.pdf"), w(7, 71, "Preview", "b.pdf", on=False)])
        r = Runner(mac, "test")
        r.tidy({"keep": ["Claude"], "minimize": ["Terminal"], "timeout": 1})
        assert r.tidied["closed"] == ["a stale Screen Recording prompt", "Notes"], r.tidied   # D7; one Cmd+Q, not per window
        assert (4, ("click",)) in mac.keys, mac.keys
        assert (2, ("cmd", "q")) in mac.keys and mac.keys.count((6, ("cmd", "m"))) == 2, mac.keys
        assert sorted(r.tidied["minimised"]) == ['"a.pdf" (Preview: its program has a window that stays)',
                                                 '"agent session" (Terminal: asked)', '"htop" (Terminal: asked)'], r.tidied
        assert sorted(r.tidied["left"]) == ['"b.pdf" (Preview: already minimised)'], r.tidied
        # D7: a permission not granted yet is the person's: left, with what to turn on and where
        ask = TidyCua(True, [w(1, 10, "Claude", "Claude"), w(4, 41, "universalAccessAuthWarn", "Accessibility Access")])
        r = Runner(ask, "test")
        r.tidy({"keep": ["Claude"]})
        assert not ask.keys and r.tidied["left"] == ['"Accessibility Access" (macOS asks for Accessibility for CuaDriver: '
                                                     'System Settings → Privacy & Security → Accessibility → turn on CuaDriver)'], r.tidied
        assert not any(k[0] == 7 and k[1] == ("cmd", "q") for k in mac.keys)   # Preview has a hidden window: not quit
        # tidy-minimize-only D2: on a person's machine nothing is closed; what would be closed is minimised
        TARGET_TIDY["me@mac"] = "minimize"
        try:
            own = TidyCua(True, [w(1, 10, "Claude", "Claude"), w(2, 20, "Messages", "Messages"),
                                 w(3, 30, "Google Chrome", "News"), w(4, 40, "universalAccessAuthWarn", "Screen Recording")])
            r = Runner(own, "test")
            r.tidy({"keep": ["Claude"], "timeout": 1})
            assert r.tidied["closed"] == [] and not any(k[1] in (("cmd", "q"), ("click",)) for k in own.keys), (r.tidied, own.keys)
            assert sorted(r.tidied["minimised"]) == ['"Messages" (Messages: the target\'s profile says tidy: minimize)',
                                                     '"News" (Google Chrome: the target\'s profile says tidy: minimize)'], r.tidied
        finally:
            TARGET_TIDY.pop("me@mac", None)
        assert tidy_match({"pid": 6, "app_name": "Terminal"}, {"app": "Terminal", "cmdline_has": "login"}, lambda p: "login -pf me")
        asks = TidyCua(True, [w(1, 10, "Claude", "Claude"), w(7, 70, "TextEdit", "Doc")], asks=[7])
        try:
            Runner(asks, "test").tidy({"keep": ["Claude"], "timeout": 0.5}); raise AssertionError("expected OutcomeFailed")
        except OutcomeFailed as e:
            assert "TextEdit did not close" in str(e) and "Don't Save" in str(e) and "nothing was answered" in str(e), e
        assert asks.keys == [(7, ("cmd", "q"))]                       # nothing answered: no second key, no click
        # Windows (scene-tidy D4, D5): two "Claude" programs told apart by pid; the driver's host and remote access
        # minimised, never closed; an already minimised window left; Explorer folders closed, the desktop not
        globals()["driver_pids"] = lambda host: {11, 15}
        globals()["process_cmdline"] = lambda host, pid: None
        win = TidyCua(False, [w(1, 10, "Claude.exe", "Claude"), w(5804, 12, "Claude.exe", "Claude"),
                              w(8, 80, "notepad.exe", "a.txt - Notepad"), w(8, 81, "notepad.exe", "b.txt - Notepad"),
                              w(9, 90, "explorer.exe", "Program Manager"), w(9, 91, "explorer.exe", "Letöltések"),
                              w(11, 110, "WindowsTerminal.exe", "Windows PowerShell"),
                              w(12, 120, "RustDesk.exe", "RustDesk"), w(14, 140, "SystemSettings.exe", "Gépház", mini=True)])
        r = Runner(win, "test")
        r.tidy({"keep": ["Claude"], "minimize": [{"pid": 5804}]})
        assert win.keys.count((8, ("alt", "f4"))) == 2 and (9, ("alt", "f4")) in win.keys, win.keys
        assert sorted(r.tidied["closed"]) == ["explorer.exe", "notepad.exe"], r.tidied
        assert sorted(r.tidied["minimised"]) == ['"Claude" (Claude.exe: asked)', '"RustDesk" (RustDesk.exe: remote access)',
                                                 '"Windows PowerShell" (WindowsTerminal.exe: it hosts the driver)'], r.tidied
        assert r.tidied["left"] == ['"Gépház" (SystemSettings.exe: already minimised)'], r.tidied
        assert not any(k[0] in (1, 11, 12) and k[1] == ("alt", "f4") for k in win.keys)   # never closed
        assert [x["window_id"] for x in win.wins if x["pid"] == 9] == [90]                 # the desktop stays
        try:
            tidy_match({"pid": 1}, {"cmdline_lacks": "--user-data-dir"}, lambda p: None); raise AssertionError("expected ValueError")
        except ValueError as e:
            assert "match by `pid`" in str(e), e
        # D6: a window that does not come to the front gets no key
        class Stuck(TidyCua):
            def call(self, tool, args, **kw):
                if tool == "bring_to_front":
                    return {}, ""
                return super().call(tool, args, **kw)
        stuck = Stuck(False, [w(1, 10, "Claude.exe", "Claude", ), w(8, 5, "notepad.exe", "a.txt - Notepad")])
        try:
            Runner(stuck, "test").tidy({"keep": ["Claude"]}); raise AssertionError("expected OutcomeFailed")
        except OutcomeFailed as e:
            assert "not in front" in str(e) and not stuck.keys, (e, stuck.keys)
    finally:
        globals()["driver_pids"], globals()["process_cmdline"] = real, real_cmd
        globals()["mac_permissions_granted"], globals()["mac_ocr"] = real_perm, real_ocr
        logger.setLevel(level)

def selftest_macos():
    """macos-target: OS per target, the tree normalised, the menu bar hidden, the front verdict, doctor rows."""
    # D3: lines measured on Claude Desktop, rewritten to the Windows vocabulary
    raw = ('- [0] AXWindow "Claude" [actions=[raise]]\n'
           '  - [2] AXWebArea "New session - Claude" [actions=[showmenu,scrolltovisible]]\n'
           '    - [5] AXButton (Hide sidebar) [actions=[press,showmenu,scrolltovisible]]\n'
           '    - AXButton (Back)\n'
           '      - [4] AXStaticText = "Claude" [actions=[showmenu,scrolltovisible]]\n'
           '    - [6] AXTextArea = "hi" (Write your prompt) [actions=[press,showmenu,scrolltovisible]]\n'
           '    - [7] AXSheet "Save changes?"\n'
           '  - [9] AXMenuBar\n'
           '    - [10] AXMenuBarItem "File" [actions=[press]]\n'
           '      - [11] AXMenuItem "Recent file.md" [id=itemSelected: actions=[cancel,press,pick]]')
    tree = mac_tree(raw)
    lines = tree.splitlines()
    assert lines[0] == '- [0] Window "Claude"', lines[0]
    assert lines[2] == '    - [5] Button "Hide sidebar" [actions=[press]]', lines[2]
    assert lines[4] == '      - [4] Text "Claude" [value="Claude"]', lines[4]
    assert lines[5] == '    - [6] Edit "Write your prompt" [value="hi" actions=[press]]', lines[5]
    assert parse(lines[3]) == (4, "Button", "Back", "")
    c = compact(tree)
    assert 'Button "Hide sidebar" (press)' in c and 'Dialog "Save changes?"' in c, c
    assert not any("WebArea" in l or l.startswith("Text") for l in c), c        # non-actions are not actions
    TARGET_OS["me@mac"] = "macos"
    kept, hidden = apply_ignore(tree.splitlines(), ignores(None, "me@mac"))
    assert hidden == 2 and not any("Recent file.md" in l for l in kept), (hidden, kept)   # the menu bar is hidden
    assert ignores(None, "user@box") == []                                                # … only on macOS
    assert mac_element({"role": "AXStaticText", "value": "x"}) == {"role": "Text", "value": "x", "label": "x"}
    vt = mac_values('- [41] CheckBox "Search and reference chats" [actions=[press]]\n- [42] Button "Save"',
                    [{"element_index": 41, "value": "0"}, {"element_index": 42}])
    assert vt.splitlines() == ['- [41] CheckBox "Search and reference chats" [value="0" actions=[press]]', '- [42] Button "Save"'], vt
    # D1, D2: a macOS target's driver connection; a declared OS; a bad one refused
    argv, env = Target("me@mac").mcp()
    assert argv[-1].endswith("~/.local/bin/cua-driver mcp") and "CUA_DRIVER_RS_TELEMETRY_ENABLED=false" in argv[-1], argv
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "t.yaml")
        open(p, "w").write("targets:\n  m: {host: m.lan, os: macos}\n  w: {host: w.lan}\n")
        assert choose_target(None, "m", {}, load_targets(p)) == ("m.lan", "m") and TARGET_OS["m.lan"] == "macos"
        open(p, "w").write("targets:\n  m: {host: m.lan, os: freebsd}\n")     # linux-target: linux is known now
        try:
            load_targets(p); raise AssertionError("expected ValueError")
        except ValueError as e:
            assert "os 'freebsd'" in str(e), e
    HOMES["me@mac"] = "/Users/me"
    assert mac_path(Target("me@mac"), "~/out/a.xlsx") == "/Users/me/out/a.xlsx"
    assert mac_path(Target("me@mac"), "$HOME/a") == "/Users/me/a"
    # D8: on macOS the cover verdict is bring_to_front's own answer, not z_index
    class MacCua:
        mac, host = True, "me@mac"
    r = Runner(MacCua(), "test")
    r.win = {"pid": 1, "window_id": 10}
    wins = [{"window_id": 10, "pid": 1, "z_index": 1, "title": "Claude"},
            {"window_id": 20, "pid": 2, "z_index": 99, "title": "Notes", "app_name": "Notes", "is_on_screen": True}]
    r.front = {"observed": {"frontmost_ordinary_window_id": 10}}
    assert r.covering(wins) == [], r.covering(wins)                     # higher z_index, but Claude is in front
    r.front = {"observed": {"frontmost_ordinary_window_id": 20}}
    assert r.covering(wins) == ['"Notes" (Notes)'], r.covering(wins)
    assert front_ok({"exact_window_effect": {"verified": True}}, 10) and not front_ok({}, 10)
    # D9: a locked screen is named
    real = globals()["screen_locked"]
    globals()["screen_locked"] = lambda host: True
    class Empty(MacCua):
        def call(self, tool, args, **kw):
            return {"windows": []}, ""
    try:
        Runner(Empty(), "test").focus("Claude"); raise AssertionError("expected RuntimeError")
    except RuntimeError as e:
        assert "the screen is locked" in str(e), e
    finally:
        globals()["screen_locked"] = real
    # doctor on a Mac
    perms = lambda: {"daemon_running": True, "accessibility": True, "screen_recording": False}
    rows = doctor_report(local=True, video=True, which=lambda x: "/usr/bin/" + x, exists=lambda p: "ffmpeg-full" not in p,
                         platform="darwin", perms=perms, version=lambda: DRIVER_VERSION)
    bad = {p: d for ok, p, d in rows if not ok}
    assert set(bad) == {"Screen Recording for CuaDriver", "ffmpeg-full"}, bad
    assert "permissions grant" in bad["Screen Recording for CuaDriver"] and bad["ffmpeg-full"] == "brew install ffmpeg-full"
    rows = doctor_report(local=True, which=lambda x: None, exists=lambda p: False, platform="darwin",
                         perms=perms, version=lambda: None)
    bad = {p: d for ok, p, d in rows if not ok}
    assert "macos/cua-setup.sh" in bad[f"Cua Driver {DRIVER_VERSION}"] and "driver daemon" in bad and "swiftc (OCR)" in bad, bad
    assert "SFNS.ttf" in video_filters([(0.0, "a")], [], 2.0, FONT["macos"])


def selftest():
    # offline: a made-up host is Windows unless a test declares it (no `uname` over SSH)
    globals()["target_os"] = lambda host, opts=None: local_os() if host == "local" else TARGET_OS.get(host, "windows")
    amap = {"app": "X", "window": "Win", "elements": {"a.b": {"label": "Add", "role": "Button"}}}
    assert resolve({"click": "@a.b"}, amap) == ({"click": {"label": "Add", "role": "Button"}}, "a.b")
    assert resolve({"focus": "@window"}, amap) == ({"focus": "Win"}, "window")
    assert resolve({"click": {"label": "Z"}}, amap) == ({"click": {"label": "Z"}}, None)
    for bad, m in (({"click": "@a.c"}, amap), ({"click": "@a.b"}, None)):
        try:
            resolve(bad, m); raise AssertionError("expected KeyError")
        except KeyError:
            pass
    # A misspelt name fails for the whole plan, before a tool could be called.
    try:
        resolve_all([{"click": "@a.b"}, {"click": "@a.x"}], amap); raise AssertionError("expected KeyError")
    except KeyError as e:
        assert "@a.x" in str(e)
    tree = ('- Window "Claude"\n  - [0] Button "Kis méret" [actions=[invoke]]\n  - [5] Text "no actions"\n'
            '  - [7] TabItem "Plugins" [actions=[select]]\n  - [9] Button "" [actions=[invoke]]\n'
            '  - [11] Text "A long description" [actions=[text]]')
    assert compact(tree) == ['Button "Kis méret" (invoke)', 'TabItem "Plugins" (select)'], compact(tree)
    assert srt([(0.0, "a"), (2.5, "b")], 4.0).splitlines()[1] == "00:00:00,000 --> 00:00:02,500"
    # driver-autostart: a target with no daemon gets one started, once, then the session connects.
    fake_server = ("import sys, json\n"
                   "for l in sys.stdin:\n"
                   "    m = json.loads(l)\n"
                   "    if 'id' in m: print(json.dumps({'jsonrpc': '2.0', 'id': m['id'], 'result': {}}), flush=True)\n")
    no_daemon = f"import sys; sys.stderr.write('cua-driver-rs: {NO_DAEMON} on pipe'); sys.exit(1)"
    started, real, level = [], (Target.mcp, globals()["start_daemon"]), logger.level
    logger.setLevel(logging.ERROR)      # the warnings below are expected
    Target.mcp = lambda self: ([sys.executable, "-c", fake_server if started else no_daemon], None)
    globals()["start_daemon"] = lambda host: started.append(host)
    try:
        with tempfile.TemporaryDirectory() as d:
            c = Cua("user@box", os.path.join(d, "a.jsonl")); c.close()
            assert started == ["user@box"], started
            started.clear(); Target.mcp = lambda self: ([sys.executable, "-c", no_daemon], None)
            try:
                Cua("user@box", os.path.join(d, "b.jsonl")); raise AssertionError("expected RuntimeError")
            except RuntimeError as e:
                assert "windows-setup.md" in str(e) and NO_DAEMON in str(e) and started == ["user@box"], e
    finally:
        Target.mcp, globals()["start_daemon"] = real

    # standard-user-daemon: another account's daemon holds the shared pipe -> this account's own pipe, started there
    pipe_denied = "import sys; sys.stderr.write('cua-driver-rs: connect to named pipe: Access denied. (os error 5)'); sys.exit(1)"
    started, seen = [], []
    old_state = os.environ.get("XDG_STATE_HOME")
    def mcp(self):
        seen.append(PIPES.get(self.host, PIPE))
        return [sys.executable, "-c", pipe_denied if self.host not in PIPES else fake_server if started else no_daemon], None
    Target.mcp = mcp
    globals()["start_daemon"] = lambda host: started.append(PIPES.get(host))
    try:
        with tempfile.TemporaryDirectory() as d:
            os.environ["XDG_STATE_HOME"] = d
            c = Cua("std@box", os.path.join(d, "c.jsonl")); c.close()
            own = account_pipe("std@box")
            assert own.startswith(PIPE + "-") and len(own) == len(PIPE) + 9 and own != account_pipe("admin@box"), own
            assert seen == [PIPE, own, own] and started == [own], (seen, started)
            assert account_pipe("T\u00e9st \u00dcser@10.0.0.5").isascii()
            PIPES.clear(); seen.clear()            # a new process: the pipe comes from the file, no denied try
            c = Cua("std@box", os.path.join(d, "c.jsonl")); c.close()
            assert seen == [own], seen
    finally:
        Target.mcp, globals()["start_daemon"] = real
        PIPES.pop("std@box", None)
        if old_state is None: os.environ.pop("XDG_STATE_HOME", None)
        else: os.environ["XDG_STATE_HOME"] = old_state
        logger.setLevel(level)

    class Refusing:                     # driver-autostart: a refused foreground is a warning, not a stop
        def call(self, tool, args, secret=False, timeout=None):
            if tool == "list_windows":
                return {"windows": [{"title": "W", "pid": 1, "window_id": 2}]}, ""
            raise RuntimeError(f"bring_to_front failed: … Windows kept foreground on hwnd 0x1; {FOREGROUND_REFUSED}.")
    r = Runner(Refusing(), "test"); r.focus("W")
    assert r.win == {"pid": 1, "window_id": 2}, r.win

    class Unverified:                   # mac-unverified-front: macOS raised the window but did not confirm the focus
        mac, host, audit = True, "user@mac", None
        def __init__(self, message):
            self.message = message
        def call(self, tool, args, secret=False, timeout=None):
            if tool == "list_windows":
                return {"windows": [{"title": "Claude", "pid": 7, "window_id": 20, "is_on_screen": True},
                                    {"title": "Open", "pid": 7, "window_id": 21, "is_on_screen": True},
                                    {"title": "Other", "pid": 8, "window_id": 30, "is_on_screen": True}]}, ""
            if tool == "bring_to_front":
                raise RuntimeError(self.message)
            return {}, ""
    real_front = globals()["mac_front"]
    globals()["mac_front"] = lambda host, audit=None: {"window_id": 20, "pid": 7, "app": "Claude", "alpha": 1.0}
    try:
        r = Runner(Unverified("bring_to_front failed: bring_to_front: exact window 20 for pid 7 was not verified as "
                              "the frontmost process's focused window (focused=false)."), "test")
        r.check_covered = lambda windows: None
        r.focus("Claude")
        assert r.win == {"pid": 7, "window_id": 20}, r.win
        assert "'Open'" in r.blocked_by and "'Other'" not in r.blocked_by and "'Claude' (window 20)" in r.blocked_by, \
            r.blocked_by
        r = Runner(Unverified("bring_to_front failed: no such window"), "test")
        r.check_covered = lambda windows: None
        try:
            r.focus("Claude"); raise AssertionError("expected RuntimeError")
        except RuntimeError as e:
            assert "no such window" in str(e), e
    finally:
        globals()["mac_front"] = real_front
    logger.setLevel(level)
    # video-redaction: an empty caption ends the one before; rectangles; spans with margins; boxes first.
    assert [l for l in srt([(0.0, "A"), (2.0, ""), (5.0, "B")], 6.0).splitlines() if "-->" in l] == \
        ["00:00:00,000 --> 00:00:02,000", "00:00:05,000 --> 00:00:06,000"]
    box = {"x": 0, "y": 270, "w": 290, "h": 762}
    assert resolve({"redact": [box]}, None) == ({"redact": [box]}, None)
    assert resolve({"redact": []}, None) == ({"redact": []}, None)
    for bad in ([{"x": 0, "y": 0, "w": 10}], [{"x": 0, "y": 0, "w": -1, "h": 5}], {"x": 0}):
        try:
            resolve({"redact": bad}, None); raise AssertionError("expected ValueError")
        except ValueError as e:
            assert "redact" in str(e)
    spans = redact_spans([box], [(5.0, [box]), (9.0, []), (12.0, [box])])
    assert spans == [(0.0, None, box), (4.5, 9.5, box), (11.5, None, box)], spans
    flt = video_filters([(1.0, "Hi: there"), (3.0, "")], spans, 20.0)
    assert flt.index("drawbox") < flt.index("drawtext") and flt.count("drawbox") == 3, flt
    assert flt.split(",\n")[0].endswith("t=fill"), flt          # the tape-level box has no end
    assert "between(t\\,4.50\\,9.50)" in flt and "gte(t\\,11.50)" in flt and "Hi\\: there" in flt
    assert "between(t\\,1.00\\,3.00)" in flt
    with tempfile.TemporaryDirectory() as d:
        t = os.path.join(d, "t.yaml")
        open(t, "w", encoding="utf-8").write("# keep me\nname: t\nmap: x\nsteps:\n  - focus: Claude\n")
        append_step(t, {"click": "@a.b"})
        append_step(t, {"type": {"text": "árvíztűrő: x", "secret": True}})
        txt = open(t, encoding="utf-8").read()
        assert txt.startswith("# keep me") and yaml.safe_load(txt)["steps"][1] == {"click": "@a.b"}, txt
        p = repair_bundle(os.path.join(d, "repair.md"), "t", 3, {"expect": "@a.b"},
                          {"expect": {"label": "Add"}}, "a.b", AssertionError("did not appear"), tree)
        body = open(p, encoding="utf-8").read()
        assert "step 3" in body and "`a.b`" in body and 'TabItem "Plugins"' in body and "Kis méret" in body
    # look-refinements: ids before actions, dialogs, texts, both ignore regions, the bundle's dialog line.
    t2 = ('- Window "App"\n  - Group "Sidebar"\n    - [1] Button "New" [actions=[invoke]]\n'
          '    - Text "Pinned"\n      - [2] Button "my chat" [actions=[invoke]]\n    - [3] Button "a project" [actions=[invoke]]\n'
          '    - Group "Primary pane"\n      - [4] Button "Filter, 1 on" [id=base-ui-_r_6c8_ actions=[expand]]\n'
          '      - [5] Text "0.1.0" [actions=[text]]\n  - Window "Update will overwrite local changes"\n'
          '    - [6] Text "1 file has been modified locally." [actions=[text]]\n    - [7] Button "Update anyway" [actions=[invoke]]\n'
          '  - [8] Group "Notifications" [actions=[invoke]]\n    - [9] Button "Dismiss" [actions=[invoke]]')
    c = compact(t2)
    assert 'Button "Filter, 1 on" (expand)' in c and 'Dialog "Update will overwrite local changes"' in c, c
    assert 'Text "0.1.0"' not in c and 'Text "0.1.0"' in compact(t2, texts=True)
    assert compact('- [1] Text "' + "x" * 200 + '" [actions=[text]]', texts=True)[0].endswith('…"')
    ign = [{"from": {"role": "Text", "label": "Pinned"}, "until": {"role": "Group", "label": "Primary pane"}},
           {"subtree": {"role": "Group", "label": "Notifications"}}]
    kept, hidden = apply_ignore(t2.splitlines(), ign)
    ck = compact(kept)
    assert hidden == 5 and not any(x in " ".join(ck) for x in ("my chat", "a project", "Dismiss", "Notifications")), (hidden, ck)
    assert 'Button "New" (invoke)' in ck and 'Button "Filter, 1 on" (expand)' in ck, ck
    with tempfile.TemporaryDirectory() as d:
        body = open(repair_bundle(os.path.join(d, "r.md"), "t", 1, {"click": "x"}, {"click": "x"}, None,
                                  AssertionError("no"), t2, ign), encoding="utf-8").read()
        assert 'Dialog "Update will overwrite local changes"' in body and "modified locally" in body, body
        assert "my chat" not in body and "5 hidden" in body, body
    t4 = ('- Window "App"\n  - Group "Main"\n    - Text "Recent artifacts"\n      - [1] Button "Recent artifacts" [actions=[expand]]\n'
          '    - [2] Hyperlink "View all" [actions=[invoke]]\n      - ListItem "my secret doc"\n'
          '  - [3] Button "Send" [actions=[invoke]]')
    k4, h4 = apply_ignore(t4.splitlines(), [{"from": {"role": "Text", "label": "Recent artifacts"}}])
    assert compact(k4) == ['Button "Send" (invoke)'] and h4 == 4, (compact(k4), h4)
    # lean-look D1: repeats print once with their count, where the first was; --new compares the unfolded lines
    assert fold_repeats(["a", "b", "a", "c", "a", "b"]) == ["a ×3", "b ×2", "c"]
    assert fold_repeats([]) == [] and fold_repeats(["x"]) == ["x"]
    t5 = "- Window \"App\"\n" + "".join(f'  - [{i}] Image "Done" [actions=[invoke]]\n' for i in range(1, 4))
    with tempfile.TemporaryDirectory() as d:
        st = os.path.join(d, "look", "App.txt")
        assert look_lines(t5, None, state=st)[0] == ['Image "Done" (invoke) ×3'], look_lines(t5, None)[0]
        assert look_lines(t5 + '  - [9] Image "Done" [actions=[invoke]]\n', None, new=True, state=st)[0] == [], \
            "one more of a repeated line is not new"
    with tempfile.TemporaryDirectory() as d:
        st = os.path.join(d, "look", "App.txt")
        look_lines(t2, ign, state=st)
        t3 = t2.replace("[7] Button \"Update anyway\"", "[7] Button \"Done\"")
        new, _, unchanged = look_lines(t3, ign, new=True, state=st)
        assert new == ['Button "Done" (invoke)'] and unchanged == 3, (new, unchanged)
        g, _, _ = look_lines(t2, ign, texts=True, grep=r'^Text "\d+\.\d', state=st)
        assert g == ['Text "0.1.0"'], g
    # runner-robustness: nth, enabled-only clicks, absent, the two kinds of target.
    rr = Runner(None, "test")
    rr.elements = [{"label": "Copy", "role": "Button", "element_token": "a"},
                   {"label": "Copy", "role": "Button", "element_token": "b", "enabled": False},
                   {"label": "Copy", "role": "Button", "element_token": "c"}]
    assert rr.find("Copy", "Button")["element_token"] == "a" and rr.find("Copy", nth=-1)["element_token"] == "c"
    assert rr.find("Copy", nth=2)["element_token"] == "b" and rr.find("Copy", nth=2, enabled_only=True)["element_token"] == "c"
    assert rr.find("Copy", nth=4) is None and rr.find("Copy", nth=-4) is None
    seq = iter([[{"label": "Stop response", "role": "Button"}], []])
    rr.snapshot = lambda: setattr(rr, "elements", next(seq, []))
    assert rr.wait_gone("Stop response", "Button", timeout=5)
    rr.snapshot = lambda: setattr(rr, "elements", [{"label": "Stop response", "role": "Button"}])
    t0 = time.time(); assert not rr.wait_gone("Stop response", timeout=0.5) and time.time() - t0 < 2
    argv, env = Target("user@host").mcp()
    assert argv[:3] == ["ssh", "-o", "BatchMode=yes"] and argv[-1].endswith(r'mcp --socket \\.\pipe\cua-driver') \
        and "set DO_NOT_TRACK=1&& " in argv[-1] and env is None, argv
    if local_os() not in OSES:              # Linux: no local driver (Windows and macOS have one)
        try:
            Target("local"); raise AssertionError("expected SystemExit off Windows and macOS")
        except SystemExit:
            pass
    # The allowlist and the audit log, with a stand-in for the MCP session (no ssh).
    with tempfile.TemporaryDirectory() as d:
        cua = Cua.__new__(Cua)
        cua.audit = open(os.path.join(d, "audit.jsonl"), "a", encoding="utf-8")
        cua._rpc = lambda method, params, timeout=None: {"result": {"content": [{"type": "text", "text": "ok"}]}}
        cua.call("type_text", {"text": "hunter2"}, secret=True)
        try:
            cua.call("run_script", {}); raise AssertionError("expected PermissionError")
        except PermissionError:
            pass
        cua.audit.close()
        log = [json.loads(l) for l in open(os.path.join(d, "audit.jsonl"), encoding="utf-8")]
        assert len(log) == 1 and log[0]["args"]["text"] == "<redacted>" and "hunter2" not in json.dumps(log), log
    # replay-guards: deny entries, a refused click sends nothing, a denied tape stops early, dialogs.
    deny = deny_entries({"deny": [{"label": "Delete"}, {"label": "Post", "prefix": True, "role": "Button"},
                                  {"match": "törl|remove"}, {"window": "Invoices", "label": "Void"}]})
    assert denied(deny, "Delete", "MenuItem") and not denied(deny, "Delete row", "Button")
    assert denied(deny, "Post invoice", "Button") and not denied(deny, "Post invoice", "MenuItem")
    assert denied(deny, "Sor TÖRLÉSE", "Button") and denied(deny, "Remove all")
    assert denied(deny, "Void", "Button", "Invoices - Demo Ltd") and not denied(deny, "Void", "Button", "Orders")
    for bad in ([{"role": "Button"}], [{"match": "("}]):
        try:
            deny_entries({"deny": bad}); raise AssertionError("expected an error")
        except (ValueError, re.error):
            pass
    try:
        check_tape_deny([({"click": "Save"}, None), ({"click": {"label": "Delete"}}, None)], deny)
        raise AssertionError("expected DeniedClick")
    except DeniedClick as e:
        assert "step 1" in str(e), e
    check_tape_deny([({"click": {"label": "Void"}}, None), ({"click": {"label": "Del", "prefix": True}}, None)], deny)

    class Fake:                         # a window with a tree and a window list that a test can change
        def __init__(self):
            self.sent, self.tree, self.wins = [], '- Window "Main"\n  - [1] Button "Delete selected" [actions=[invoke]]', []
        def call(self, tool, args, secret=False, timeout=None):
            self.sent.append(tool)
            if tool == "list_windows":
                return {"windows": [{"title": "Main", "pid": 7, "window_id": 1}] + self.wins}, ""
            if tool == "get_window_state":
                return {"elements": [{"label": "Delete selected", "role": "Button", "element_token": "t"}]}, self.tree
            return {}, "ok"
    level = logger.level; logger.setLevel(logging.ERROR)      # the warnings below are expected
    f = Fake(); r = Runner(f, "test"); r.deny = deny_entries({"deny": [{"match": "delete"}]}); r.focus("Main")
    try:
        r.step({"click": {"label": "Delete", "prefix": True}}); raise AssertionError("expected DeniedClick")
    except DeniedClick as e:
        assert "click" not in f.sent and "Delete selected" in str(e), (f.sent, e)
    tape = {"dialogs": ["Import products", {"title": "Saved", "prefix": True}]}
    plan = [({"focus": "Main"}, None), ({"expect": {"label": "Confirm", "role": "Window"}}, None)]
    ok = expected_dialogs(tape, None, plan)
    assert ok("Import products") and ok("Saved 3 rows") and ok("Main") and ok("Confirm") and not ok("Error")
    f = Fake(); r = Runner(f, "test"); r.expected = ok; r.focus("Main")
    f.wins = [{"title": "Import products", "pid": 7, "window_id": 2}, {"title": "", "pid": 7, "window_id": 3},
              {"title": "Error", "pid": 8, "window_id": 4}]
    r.step({"click": {"label": "Delete selected", "effect": "none"}})   # planned window, an untitled one, another process
    f.wins.append({"title": "Error", "pid": 7, "window_id": 5})
    try:
        r.step({"key": "Enter"}); raise AssertionError("expected AssertionError")
    except AssertionError as e:
        assert 'window "Error"' in str(e) and f.sent[-1] == "list_windows", (e, f.sent)
    f = Fake(); r = Runner(f, "test"); r.expected = ok; r.focus("Main")
    f.tree += '\n  - Window "Are you sure?"\n    - [2] Button "Yes" [actions=[invoke]]'
    r.dirty = True
    try:
        r.check_dialogs(); raise AssertionError("expected AssertionError")
    except AssertionError as e:
        assert 'dialog "Are you sure?"' in str(e), e
    r.expected = None; r.check_dialogs()                     # act and look: no dialog check
    # map-answers: a dialog an answer closes is no failure, an unanswered one still is, and an answer's own
    # steps (its click on the card's X) are not stopped by the card they close
    f = Fake(); r = Runner(f, "test"); r.expected = ok; r.focus("Main")
    base, card = f.tree, ('\n  - Window "Auto-sync requires access"\n    - [2] Button "Grant access" [actions=[invoke]]'
                        '\n    - [3] Button "Close" [actions=[invoke]]')
    def closes():
        f.tree = base; r.snapshot(); return True
    f.tree, r.dirty, r.answer_prompts = base + card, True, closes
    r.check_dialogs()
    f.tree, r.dirty, r.answer_prompts = base + card, True, lambda: False
    try:
        r.check_dialogs(); raise AssertionError("expected AssertionError")
    except AssertionError as e:
        assert 'dialog "Auto-sync requires access"' in str(e), e
    r.answering = True; r.check_dialogs(); r.answering = False
    logger.setLevel(level)
    # box-lock: free, held by a live process, by a lease, a crashed holder, the same holder, unlock.
    with tempfile.TemporaryDirectory() as d:
        clock, live = [1000.0], set()
        env = {k: os.environ.pop(k, None) for k in ("DESKTAPE_HOLDER", "CLAUDE_CODE_SESSION_ID", "DESKTAPE_LABEL")}
        try:
            def as_(holder, label):
                os.environ["DESKTAPE_HOLDER"], os.environ["DESKTAPE_LABEL"] = holder, label
                return BoxLock("user@box", d, alive=lambda p: p in live, now=lambda: clock[0])
            a, b = as_("A", "proj-a"), as_("B", "proj-b")
            assert a.try_acquire("run x.yaml") is None
            live.add(os.getpid())                            # A's command is running
            other = b.try_acquire("look")
            assert other and other["holder"] == "A" and "running as pid" in describe_lock(other), other
            a.release(); live.clear()                        # A's command ended: its lease keeps the target
            assert b.try_acquire("look")["holder"] == "A" and a.try_acquire("act y") is None
            a.release(); clock[0] += LEASE + 1               # the lease ran out
            assert b.try_acquire("look") is None and b.read()["holder"] == "B"
            assert a.unlock().startswith("held by another session") and b.read()["holder"] == "B"
            assert b.unlock() is None and a.read() is None and a.unlock() == "not held"
            clock[0] += 5; assert a.try_acquire("run z") is None   # crashed: pid gone, its own until set at start
            clock[0] += LEASE + 1; assert b.try_acquire("look") is None
            t0 = time.time()
            try:
                a.acquire("look", wait=0); raise AssertionError("expected TargetBusy")
            except TargetBusy as e:
                assert "user@box is held by proj-b (look, since" in str(e) and time.time() - t0 < 1, e
            open(a.mutex, "w").close(); os.utime(a.mutex, (time.time() - 60,) * 2)
            logger.setLevel(logging.ERROR)
            assert b.try_acquire("look") is None and not os.path.exists(a.mutex)   # a leftover mutex is cleared
            logger.setLevel(level)
            del os.environ["DESKTAPE_HOLDER"]
            p = BoxLock("user@box", d, alive=lambda p: False, now=lambda: clock[0])
            assert not p.keeps and p.holder == f"pid{os.getpid()}"
        finally:
            for k, v in env.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v
    # step-effect-check: a call past its deadline, a click that opened a modal, no effect, strikes, status, alert.
    global EFFECT_WAIT
    wait0, scale0 = EFFECT_WAIT, os.environ.get("DESKTAPE_CALL_DEADLINE")
    EFFECT_WAIT, os.environ["DESKTAPE_CALL_DEADLINE"] = 0.4, "0.05"         # 6 s → 0.3 s for an action
    silent = ("import sys, json\n"
              "for l in sys.stdin:\n"
              "    m = json.loads(l)\n"
              "    if m.get('method') == 'initialize': print(json.dumps({'jsonrpc': '2.0', 'id': m['id'], 'result': {}}), flush=True)\n")
    real_mcp, level = Target.mcp, logger.level
    logger.setLevel(logging.CRITICAL)
    Target.mcp = lambda self: ([sys.executable, "-c", silent], None)
    try:
        with tempfile.TemporaryDirectory() as d:
            c, seen = Cua("user@box", os.path.join(d, "a.jsonl")), []
            c.on_blocked = lambda tool, args, waited: seen.append(tool)
            first, t0 = c.p.pid, time.time()
            try:
                c.call("click", {"pid": 7, "window_id": 1}); raise AssertionError("expected CallBlocked")
            except CallBlocked as e:
                assert 0.25 < e.waited < 2 and time.time() - t0 < 3 and seen == ["click"], (e.waited, seen)
            assert c.p.pid != first, "a blocked call must leave a new connection"
            c.close()
            log = [json.loads(l) for l in open(os.path.join(d, "a.jsonl"), encoding="utf-8")]
            assert log[-1]["blocked"] and log[-1]["tool"] == "click", log
    finally:
        Target.mcp = real_mcp

    class Screen:                       # a window whose tree and windows the test changes per call
        def __init__(self, tree, on_click=None, wins=()):
            self.tree, self.on_click, self.wins, self.sent = tree, on_click, list(wins), []
        def call(self, tool, args, secret=False, timeout=None):
            self.sent.append(tool)
            if tool == "list_windows":
                return {"windows": [{"title": "Main", "pid": 7, "window_id": 1, "bounds": {"width": 900, "height": 700}}]
                        + self.wins}, ""
            if tool == "get_window_state":
                els = [{"label": m.group(2), "role": m.group(1), "element_token": m.group(2), "element_index": int(i)}
                       for i, m in ((re.search(r"\[(\d+)\]", l).group(1), re.search(r'\] (\w+) "([^"]*)"', l))
                                    for l in self.tree.splitlines() if re.search(r"\[\d+\]", l))]
                return {"elements": els}, self.tree
            if tool in ("click", "type_text") and self.on_click:
                self.on_click(self, tool, args)
            return {}, "ok"
    base = '- Window "Main"\n  - [1] Button "Apply" [actions=[invoke]]\n  - [2] Edit "Path" [actions=[set_value]]'
    assert shape(base + "\n\nInvalidated snapshots s1: their element_tokens are stale.") == shape(base)
    sc = Screen(base); r = Runner(sc, "test"); r.focus("Main")
    t0 = time.time()
    try:
        r.step({"click": "Apply"}); raise AssertionError("expected NoEffect")
    except NoEffect as e:
        assert 'click on Button "Apply"' in str(e) and time.time() - t0 < 2, e
    r.step({"click": {"label": "Apply", "effect": "none"}})
    sc.on_click = lambda w, tool, args: setattr(w, "tree", w.tree + '\n  - Text "Applied"')
    r.step({"click": "Apply"})                                              # the tree changed: an effect
    sc = Screen(base); r = Runner(sc, "test"); r.focus("Main")
    try:
        r.step({"type": "C:\\x.xls"}); raise AssertionError("expected NoEffect")       # a field that ignores typing
    except NoEffect as e:
        assert "does not show" in str(e), e
    sc.on_click = lambda w, tool, args: setattr(w, "tree", w.tree.replace('Edit "Path"', f'Edit "Path" [value="{args["text"]}"]'))
    r.step({"type": "C:\\x.xls"}); r.step({"type": {"text": "hunter2", "secret": True}})
    os.environ["DESKTAPE_SELFTEST_PW"] = "hunter3"
    r.step({"type": {"env": "DESKTAPE_SELFTEST_PW", "secret": True}})
    try:
        r.step({"type": {"env": "DESKTAPE_SELFTEST_PW"}}); raise AssertionError("expected ValueError")
    except ValueError as e:
        assert "secret: true" in str(e)
    # secret-set: a set value from the controller's environment reaches set_value, never the step or the audit line
    got = []
    sc = Screen(base); real_call = sc.call
    sc.call = lambda tool, args, secret=False, timeout=None: (got.append((tool, args, secret)), real_call(tool, args))[1]
    r = Runner(sc, "test"); r.focus("Main")
    r.step({"set": {"label": "Path", "role": "Edit", "env": "DESKTAPE_SELFTEST_PW", "secret": True}})
    sv = [(a, sec) for t, a, sec in got if t == "set_value"]
    assert sv == [({"pid": 7, "window_id": 1, "element_token": "Path", "value": "hunter3"}, True)], sv
    assert hide_secret({"set": {"label": "Path", "value": "hunter3", "secret": True}})["set"]["value"] == "<redacted>"
    for bad, word in (({"label": "Path", "env": "DESKTAPE_SELFTEST_PW"}, "secret: true"),
                      ({"label": "Path", "env": "DESKTAPE_SELFTEST_PW", "value": "x", "secret": True}, "exactly one"),
                      ({"label": "Path", "secret": True}, "exactly one")):
        try:
            check_selectors([({"set": bad}, None)]); raise AssertionError(f"accepted {bad}")
        except ValueError as e:
            assert word in str(e), e
    try:
        r.step({"set": {"label": "Path", "env": "DESKTAPE_SELFTEST_NOPE", "secret": True}})
        raise AssertionError("expected ValueError")
    except ValueError as e:
        assert str(e).startswith("set: ") and "not set" in str(e), e
    # focus-app: two windows titled "Claude", a browser's and the app's; `app:` picks the program, or fails
    class TwoWins(Screen):
        def call(self, tool, args, secret=False, timeout=None):
            if tool == "list_windows":
                return {"windows": [{"title": "Claude", "app_name": "chrome.exe", "pid": 5, "window_id": 2},
                                    {"title": "Claude", "app_name": "Claude.exe", "pid": 6, "window_id": 3}]}, ""
            return super().call(tool, args, secret, timeout)
    r = Runner(TwoWins(base), "test")
    r.focus({"title": "Claude", "app": "claude"}); assert r.win == {"pid": 6, "window_id": 3} and r.app == "Claude.exe", r.win
    class Prefixed(Screen):              # a dict focus is exact unless `prefix: true` (devauth review, 2026-11-22)
        def call(self, tool, args, secret=False, timeout=None):
            if tool == "list_windows":
                return {"windows": [{"title": "Claude Code", "app_name": "Claude.exe", "pid": 4, "window_id": 1},
                                    {"title": "Claude", "app_name": "Claude.exe", "pid": 6, "window_id": 3}]}, ""
            return super().call(tool, args, secret, timeout)
    rp = Runner(Prefixed(base), "test")
    rp.focus({"title": "Claude", "app": "claude"}); assert rp.title == "Claude" and rp.win["pid"] == 6, rp.title
    rp.focus({"title": "Claude", "prefix": True}); assert rp.title == "Claude Code" and rp.win["pid"] == 4, rp.title
    r.focus("Claude"); assert r.win["pid"] == 5, r.win                    # no app: the first, as before
    try:
        r.focus({"title": "Claude", "app": "msedge", "timeout": 0.3}); raise AssertionError("expected RuntimeError")
    except RuntimeError as e:
        assert "of the program 'msedge'" in str(e) and "chrome.exe" in str(e), e
    # focus-window-id: three Chrome profiles with one title; `window_id` picks one, the others are named
    class ThreeProfiles(Screen):
        def call(self, tool, args, secret=False, timeout=None):
            if tool == "list_windows":
                return {"windows": [{"title": "CRM - Google Chrome", "app_name": "chrome.exe", "pid": 5, "window_id": i}
                                    for i in (10, 20, 30)] +
                                   [{"title": "Inbox", "app_name": "chrome.exe", "pid": 5, "window_id": 40}]}, ""
            return super().call(tool, args, secret, timeout)
    r = Runner(ThreeProfiles(base), "test")
    r.focus("CRM - Google Chrome")
    assert r.win["window_id"] == 10 and [x["window_id"] for x in r.same_title] == [20, 30], (r.win, r.same_title)
    r.focus({"title": "CRM - Google Chrome", "window_id": 30}); assert r.win["window_id"] == 30 and r.title == "CRM - Google Chrome"
    r.focus({"window_id": "20"}); assert r.win["window_id"] == 20 and r.title == "CRM - Google Chrome", r.win
    r.focus({"title": " - Google Chrome", "suffix": True, "window_id": 30}); assert r.win["window_id"] == 30, r.win
    for want, word in (({"window_id": 99, "timeout": 0.2}, "no window has that id"),
                       ({"title": "Notes", "window_id": 40}, "titled 'Inbox'")):
        try:
            r.focus(want); raise AssertionError(f"accepted {want}")
        except RuntimeError as e:
            assert str(e).startswith("no window titled") and word in str(e), e
    assert window_arg('{title: " - Google Chrome", suffix: true}') == {"title": " - Google Chrome", "suffix": True}
    assert window_arg("Claude") == "Claude" and window_name({"title": "A", "window_id": 3}) == "A #3"
    try:
        window_arg("{suffix: true}"); raise AssertionError("accepted a mapping with no title")
    except SystemExit:
        pass
    # unique-selector: two Edits named "Path"; `unique: true` fails before set_value, without it the first is set
    got = []
    sc = Screen(base + '\n  - [3] Edit "Path" [actions=[set_value]]'); real_call = sc.call
    sc.call = lambda tool, args, secret=False, timeout=None: (got.append(tool), real_call(tool, args))[1]
    r = Runner(sc, "test"); r.focus("Main")
    try:
        r.step({"set": {"label": "Path", "role": "Edit", "value": "x", "unique": True}}); raise AssertionError("expected AmbiguousElement")
    except AmbiguousElement as e:
        assert str(e).startswith("2 enabled elements match") and "set_value" not in got, (e, got)
    r.step({"set": {"label": "Path", "role": "Edit", "value": "x"}}); assert "set_value" in got
    try:
        check_selectors([({"click": {"label": "Path", "unique": True, "nth": 2}}, None)]); raise AssertionError("accepted")
    except ValueError as e:
        assert "contradict" in str(e), e
    assert compact(['  - [1] Button "Back" [id=a enabled=false actions=[invoke]]',
                    '  - [2] Edit "Jelszó" [password=yes id=j actions=[set_value,text]]']) == \
        ['Button "Back" (disabled)', 'Edit "Jelszó" (set_value,text, password)']
    # driver-054: the version from the handshake decides the arguments; is_password marks a line and gates a selector
    assert driver_version("cua-driver 0.55.0") == (0, 55, 0) and driver_version(None) is None and driver_version("x") is None
    assert lean_driver((0, 55, 0)) and lean_driver((0, 35, 0)) and not lean_driver((0, 34, 1)) and not lean_driver(None)
    for ver, lean in (((0, 55, 0), True), ((0, 34, 1), False), (None, False)):
        c, sent = Cua.__new__(Cua), []
        c.version, c.audit, c.on_blocked = ver, io.StringIO(), None
        c._rpc = lambda m, prm, timeout=None: (sent.append(prm["arguments"]), {"result": {"content": [{"type": "text", "text": "t"}]}})[1]
        c.call("get_window_state", {"pid": 1, "window_id": 2})
        c.call("get_window_state", {"pid": 1, "window_id": 2, "include_accessibility_tree": False})
        assert (sent[0].get("tree_format") == "both" and sent[0]["max_elements"] == TREE_MAX) == lean, (ver, sent)
        assert "tree_format" not in sent[1], sent
    tree = '- Window "W"\n  - [3] Edit "Jelszó" [id=jelszo actions=[set_value]]\n  - [4] Edit "Email"'
    marked = mark_passwords(tree, [{"element_index": 3, "is_password": True}, {"element_index": 4, "is_password": False}])
    assert '[3] Edit "Jelszó" [password=yes id=jelszo' in marked and '[4] Edit "Email"' in marked.splitlines()[2], marked
    assert mark_passwords('  - [4] Edit "P"', [{"element_index": 4, "isPassword": True}]) == '  - [4] Edit "P" [password=yes]'
    assert mark_passwords('  - [10] Edit "Jelszo" [actions=[press]]', [{"element_index": 10, "subrole": "AXSecureTextField"}]) == \
        '  - [10] Edit "Jelszo" [password=yes actions=[press]]'        # mac-password-subrole
    assert is_password({"subrole": "AXSecureTextField"}) and not is_password({"subrole": "AXTextField"}) and not is_password({})
    own = '  - [18] Edit "Jelszo" [id=p password actions=[set_value,text]]'     # as 0.55.0 writes it (measured)
    assert mark_passwords(own, [{"element_index": 18, "is_password": True}]) == own
    assert compact([own]) == ['Edit "Jelszo" (set_value,text, password)']
    class Pw(Screen):
        def call(self, tool, args, secret=False, timeout=None):
            sc, text = super().call(tool, args, secret, timeout)
            if tool == "get_window_state":
                for e in sc["elements"]:
                    if e["element_index"] == 3:
                        e["is_password"] = True
            return sc, text
    got = []
    sc = Pw(base + '\n  - [3] Edit "Secret" [actions=[set_value]]'); real_call = sc.call
    sc.call = lambda tool, args, secret=False, timeout=None: (got.append(tool), real_call(tool, args))[1]
    r = Runner(sc, "test"); r.focus("Main")
    r.step({"set": {"label": "Secret", "role": "Edit", "env": "DESKTAPE_SELFTEST_PW", "secret": True, "password": True}})
    assert got.count("set_value") == 1, got
    try:
        r.step({"set": {"label": "Path", "role": "Edit", "value": "x", "password": True}}); raise AssertionError("expected NotPassword")
    except NotPassword as e:
        assert "not reported as a password field" in str(e) and got.count("set_value") == 1, (e, got)
    # value-prefix-check: the window's top Document must start with the address; a frame's or a query's copy is not it
    pre = "https://accounts.example/signin/pwd?"
    doc = lambda d, v, i: f'\n{" " * d}- [{i}] Document "Sign in" [value="{v}" actions=[scroll]]'
    # Chrome's own controls can be Documents too (measured: "Keresés ikon"); `id: RootWebArea` keeps to the pages
    r = Runner(Screen(base + '\n  - [6] Document "Keresés ikon" [id=view_1011 actions=[invoke]]'
                      + doc(4, pre + "a=1", 7).replace("actions=", "id=RootWebArea actions=")), "test"); r.focus("Main")
    r.step({"check_value": {"role": "Document", "id": "RootWebArea", "prefix": pre, "timeout": 0}})
    try:
        r.step({"check_value": {"role": "Document", "prefix": pre, "timeout": 0}}); raise AssertionError("expected WrongValue")
    except WrongValue as e:
        assert "reports no value" in str(e), e
    for tree, ok, said in ((doc(2, pre + "a=1", 7) + doc(6, "https://evil.example/", 8), True, ""),
                           (doc(2, "https://evil.example/?u=" + pre, 7) + doc(6, pre + "a=1", 8), False, "does not start with"),
                           (doc(2, pre + "a=1", 7) + doc(2, pre + "b=2", 8), False, "2 Document elements are at the top"),
                           ("", False, "no Document is in")):
        r = Runner(Screen(base + tree), "test"); r.focus("Main")
        try:
            r.step({"check_value": {"role": "Document", "prefix": pre, "timeout": 0}})
            assert ok, tree
        except WrongValue as e:
            assert not ok and said in str(e) and str(e).endswith(WRONG_VALUE_END), (tree, e)
    try:
        check_selectors([({"check_value": {"role": "Document"}}, None)]); raise AssertionError("expected ValueError")
    except ValueError as e:
        assert "check_value needs {role, prefix}" in str(e), e
    # mac-address-bar: the browser's own Edit outside the page; a page's fake bar (an ARIA toolbar) is inside it
    bar = lambda v, i=5: f'\n      - [{i}] Edit "Address and search bar" [value="{v}" actions=[press]]'
    page = ('\n    - [9] WebArea "Sign in"\n      - [10] Toolbar "Fake"'
            '\n        - [11] Edit "Address and search bar" [value="accounts.example/signin/pwd?hl=hu" actions=[press]]'
            '\n      - [12] Edit "Email" [value="x" actions=[press]]\n    - [14] PopUpButton "Tab search" [actions=[press]]')
    mwin = '- Window "Main"\n  - Group "Main"\n      - [1] Button "Back" [actions=[press]]'
    assert address_bars(mwin + bar("a/") + page) == [5], address_bars(mwin + bar("a/") + page)
    for tree, ok, said in ((bar("accounts.example/signin/pwd?hl=hu") + page, True, ""),
                           (bar("https://accounts.example/signin/pwd?hl=hu") + page, True, ""),
                           (bar("http://accounts.example/signin/pwd?hl=hu") + page, False, "does not start with"),
                           (bar("evil.example/?u=accounts.example/signin/pwd?") + page, False, "does not start with"),
                           (bar("accounts.example.evil.example/signin/pwd?") + page, False, "does not start with"),
                           (bar("/tmp/spoof.html") + page, False, "does not start with"),
                           (page, False, "no address bar"),
                           (bar("accounts.example/signin/pwd?") + bar("x", 6) + page, False, "2 Edit elements are outside")):
        r = Runner(Screen(mwin + tree), "test"); r.focus("Main")
        try:
            r.step({"check_value": {"address_bar": True, "prefix": pre, "timeout": 0}})
            assert ok, tree
        except WrongValue as e:
            assert not ok and said in str(e) and str(e).endswith(WRONG_VALUE_END), (tree, e)
    assert address_matches("accounts.example/a", "accounts.example/") and not address_matches("http://x.example/", "https://x.example/")
    for bad, said in (({"address_bar": True, "prefix": "https://accounts.example"}, "the '/' after it"),
                      ({"address_bar": True, "prefix": "https://accounts.example?x"}, "the '/' after it"),
                      ({"address_bar": True, "role": "Edit", "prefix": pre}, "takes no role"),
                      ({"address_bar": "yes", "prefix": pre}, "takes no role"),
                      ({"address_bar": True}, "needs {role, prefix}")):
        try:
            check_selectors([({"check_value": bad}, None)]); raise AssertionError(f"expected ValueError for {bad}")
        except ValueError as e:
            assert said in str(e), (bad, e)
    check_selectors([({"check_value": {"address_bar": True, "prefix": "accounts.example/signin/"}}, None)])
    # win-hotkey-guard: a root address without its "/", and typing right after a Win-key hotkey
    assert address_matches("example.com", "https://example.com/") and address_matches("https://example.com", "https://example.com/")
    assert not address_matches("example.com.evil.example", "https://example.com/") and not address_matches("example.co", "example.com/")
    for plan, ok in (([{"hotkey": ["win", "r"]}, {"type": "x"}], False), ([{"hotkey": ["win", "r"]}, {"key": "enter"}], False),
                     ([{"hotkey": ["win", "r"]}, {"type": {"text": "x", "into": "Futtatás"}}], True),
                     ([{"hotkey": ["win", "r"]}, {"focus": "Futtatás"}, {"type": "x"}], True),
                     ([{"hotkey": ["win", "down"]}, {"type": "x"}], True), ([{"hotkey": ["ctrl", "t"]}, {"type": "x"}], True)):
        try:
            check_selectors([(st, None) for st in plan]); assert ok, plan
        except ValueError as e:
            assert not ok and "right after a Win-key hotkey" in str(e), (plan, e)
    r = Runner(Screen(base), "test"); r.focus({"title": "ain", "suffix": True}); assert r.title == "Main", r.title
    try:
        r.focus({"title": "M", "prefix": True, "suffix": True}); raise AssertionError("expected ValueError")
    except ValueError as e:
        assert "contradict" in str(e), e
    # type-verify-whole: a keystroke lost after the 40th character is caught, retyped in chunks, or the step fails
    url = "https://host.example/a/long/path/to/the/api/studio/mcp/"
    for drops, ok in ((1, True), (99, False)):
        sc = Screen(base); r = Runner(sc, "test"); r.focus("Main")
        sent, typed = [], []
        def on_type(w, tool, args, drops=drops):
            if tool != "type_text":
                return
            sent.append(args["text"]); typed.append(args["text"])
            whole = "".join(typed)
            if len(sent) <= drops and len(whole) >= len(url):    # the lost keystroke: the "s" of "studio"
                whole = whole.replace("/studio/", "/tudio/")
            w.tree = re.sub(r'Edit "Path"( \[value="[^"]*"\])?', f'Edit "Path" [value="{whole}"]', w.tree)
        def call(tool, args, real=sc.call, **kw):
            if tool == "hotkey" and args["keys"][-1] == "a":
                typed.clear()                                     # select all: the next typing replaces it
            return real(tool, args, **kw)
        sc.on_click, sc.call = on_type, call
        if ok:
            r.step({"type": url})
            assert sent[0] == url and len(sent) > 2 and all(len(x) <= TYPE_CHUNK for x in sent[1:]), sent
        else:
            try:
                r.step({"type": url}); raise AssertionError("expected the mismatch to fail")
            except AssertionError as e:
                assert "the field reads" in str(e) and "/tudio/" in str(e) and url in str(e), e
    sc = Screen(base); r = Runner(sc, "test"); r.focus("Main"); typed = []      # the text in a label, not a value
    def on_label(w, tool, args):
        if tool == "type_text":
            typed.append(args["text"]); whole = "".join(typed)
            whole = whole.replace("/studio/", "/tudio/") if len(typed) == 1 else whole
            w.tree = re.sub(r'Edit "Path[^"]*"', f'Edit "Path {whole}"', w.tree)
    sc.on_click = on_label
    real = sc.call
    sc.call = lambda tool, args, **kw: (typed.clear() if tool == "hotkey" else None) or real(tool, args, **kw)
    r.step({"type": url}); assert len(typed) > 1 and "".join(typed) == url, typed
    sc = Screen(base); r = Runner(sc, "test"); r.focus("Main"); sent = []
    sc.on_click = lambda w, tool, args: (sent.append(args["text"]), setattr(
        w, "tree", w.tree.replace('Edit "Path"', f'Edit "Path" [value="{"".join(sent)}"]', 1) if len(sent) == 3 else w.tree))
    r.step({"type": {"text": "abcdefghij", "chunk": 4}}); assert sent == ["abcd", "efgh", "ij"], sent
    try:
        r.step({"type": {"text": "x", "chunk": 0}}); raise AssertionError("expected ValueError")
    except ValueError as e:
        assert "chunk" in str(e), e
    sc = Screen(base); r = Runner(sc, "test"); r.focus("Main")
    # file-outcome-and-typing: typing modes
    calls = []
    sc.on_click = lambda w, tool, args: (calls.append(args["text"]), setattr(w, "tree", w.tree + f'\n  - Text "{args["text"]}"'))
    r.step({"type": {"text": "ab", "typing": "human"}}); assert calls == ["ab"], calls       # test mode: fast
    r.mode, calls[:] = "video", []
    r.step({"type": {"text": "ab", "typing": "human", "typing_cps": 1000}}); assert calls == ["a", "b"], calls
    r.mode = "test"
    for bad, word in (({"text": "x", "typing": "slow"}, "fast, human or paste"),
                      ({"text": "pw", "typing": "paste", "secret": True}, "never pasted")):
        try:
            r.step({"type": bad}); raise AssertionError("expected ValueError")
        except ValueError as e:
            assert word in str(e), e
    sc.host, sc.audit = "fake", None
    global os_clipboard
    real_clip, pasted = os_clipboard, []
    os_clipboard = lambda host, text, audit=None: pasted.append(text) or {"clip": True}
    keys = []
    real_call = sc.call
    def call(tool, args, **kw):
        if tool == "hotkey":
            keys.append(args["keys"]); sc.tree += '\n  - Text "long text"'
        return real_call(tool, args, **kw)
    sc.call = call
    try:
        r.step({"type": {"text": "long text", "typing": "paste"}})
    finally:
        os_clipboard = real_clip; sc.call = real_call
    assert pasted == ["long text"] and keys == [["ctrl", "v"]], (pasted, keys)
    # a map's failure_lines: false — a new line saying "failed" is content, not a failure
    sc.tree = base + '\n  - Text "x"'; r.failure_lines = False; sc.on_click = lambda w, tool, args: setattr(
        w, "tree", w.tree + '\n  - Text "a failed step leaves a repair note"')
    r.step({"click": {"label": "Apply", "expect": {"shows": "repair note"}}})
    r.failure_lines = True
    # file-outcome-and-typing: a file as an outcome
    global remote_file_state
    real_state, states = remote_file_state, {}
    remote_file_state = lambda host, path: states.get(path)
    try:
        assert r.outcome_missing({"file": "out.xlsx"}, [], "", {}) == ["the file 'out.xlsx' did not appear"]
        states["out.xlsx"] = (10, 5)
        assert r.outcome_missing({"file": "out.xlsx"}, [], "", {}, (10, 5)) == ["the file 'out.xlsx' did not change"]
        assert r.outcome_missing({"file": "out.xlsx"}, [], "", {}, (9, 4)) == []
        assert r.outcome_missing({"file": "out.xlsx"}, [], "", {}, None) == []
        r.step({"expect": {"file": "out.xlsx", "timeout": 0}})
        try:
            r.step({"expect": {"file": "none.xlsx", "timeout": 0}}); raise AssertionError("expected OutcomeFailed")
        except OutcomeFailed as e:
            assert "'none.xlsx' did not appear" in str(e), e
    finally:
        remote_file_state = real_state
    dlg = base + '\n  - Window "Delete?"\n    - [3] Button "OK" [actions=[invoke]]'
    sc = Screen(dlg, on_click=lambda w, tool, args: setattr(w, "tree", w.tree + '\n  - Text "busy"'))
    r = Runner(sc, "test"); r.focus("Main")
    try:
        r.step({"click": "OK"}); raise AssertionError("expected NoEffect")  # changed, but the dialog stayed
    except NoEffect as e:
        assert "'Delete?' is still open" in str(e), e
    sc.on_click = lambda w, tool, args: setattr(w, "tree", base)
    r.step({"click": "OK"})
    modal = {"title": "Open", "pid": 7, "window_id": 9}
    def opens_modal(w, tool, args):
        w.wins.append(modal); raise CallBlocked("click", args, 6.0)
    sc = Screen(base, on_click=opens_modal); r = Runner(sc, "test"); r.focus("Main")
    r.step({"click": {"label": "Apply", "expect": {"opens": "Open"}}})     # blocked, but it opened its window
    sc = Screen(base, on_click=opens_modal); r = Runner(sc, "test"); r.focus("Main")
    try:                                                                    # step-outcome-check D4: unnamed
        r.step({"click": "Apply"}); raise AssertionError("expected OutcomeFailed")
    except OutcomeFailed as e:
        assert "nobody planned opened: 'Open'" in str(e), e
    sc = Screen(base, on_click=lambda w, tool, args: (_ for _ in ()).throw(CallBlocked("click", args, 6.0)))
    r = Runner(sc, "test"); r.focus("Main")
    try:
        r.step({"click": "Apply"}); raise AssertionError("expected OutcomeFailed")
    except OutcomeFailed as e:                                              # D3: said by the window in front
        assert "could not be delivered" in str(e) and "'Main'" in str(e) and "already open before" in str(e), e
    with tempfile.TemporaryDirectory() as d:
        env = {k: os.environ.pop(k, None) for k in ("DESKTAPE_HOLDER", "CLAUDE_CODE_SESSION_ID", "DESKTAPE_LABEL",
                                                    "DESKTAPE_ALERT_CMD")}
        try:
            os.environ.update(DESKTAPE_HOLDER="A", DESKTAPE_LABEL="proj-a",
                              DESKTAPE_ALERT_CMD=f'cat >> "{os.path.join(d, "alerts.txt")}"')
            lk = BoxLock("user@box", os.path.join(d, "locks"), alive=lambda p: False)
            lk.try_acquire("act x"); passed(lk, "first")
            for i in range(STRIKES):
                st = strike(lk, "user@box", f"step {i}", NoEffect("no effect: nothing changed"), d, base)
            assert st["state"] == "stuck" and st["strikes"] == STRIKES and os.path.exists(st["stuck"]), st
            assert "step 0" in open(st["stuck"], encoding="utf-8").read()
            lk.release(); lk.try_acquire("act y")                       # the status survives a new command
            line = status_line("user@box", lk.read())
            assert "proj-a stuck" in line and f"strikes {STRIKES}/{STRIKES}" in line and "stuck.md" in line, line
            alerts = open(os.path.join(d, "alerts.txt"), encoding="utf-8").read()
            assert alerts.count("desktape user@box: stuck") == 1 and "step 2" in alerts, alerts
            a_ = argparse.Namespace(host="user@box", window="Main", map=None, append=None)
            with open(os.devnull, "w") as null, contextlib.redirect_stdout(null):
                assert act_step(a_, {"click": "Apply"}, None, {"click": {"label": "Apply"}}, None, [], lk) == 4
            passed(lk, "look"); assert lk.read()["strikes"] == 0 and status_line("user@box", None) == "user@box: free"
        finally:
            for k, v in env.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v
    EFFECT_WAIT = wait0
    if scale0 is None:
        os.environ.pop("DESKTAPE_CALL_DEADLINE", None)
    else:
        os.environ["DESKTAPE_CALL_DEADLINE"] = scale0
    logger.setLevel(level)
    # covered-window-guard: another program's window on top stops a run and warns in act.
    class Stack:
        def __init__(self, extra):
            self.extra = extra
        def call(self, tool, args, secret=False, timeout=None):
            if tool == "list_windows":
                return {"windows": [{"title": "Claude", "pid": 1, "window_id": 10, "z_index": 5, "is_on_screen": True,
                                     "app_name": "claude.exe", "bounds": {"x": 0, "y": 0, "width": 1920, "height": 1032}},
                                    {"title": "Cua.AgentCursorOverlay.default", "pid": 2, "window_id": 11, "z_index": 9,
                                     "is_on_screen": True, "app_name": "cua-driver.exe",
                                     "bounds": {"x": 0, "y": 0, "width": 1920, "height": 1080}}] + self.extra}, ""
            return {}, "ok"
    q = {"title": "Kérdés", "pid": 3, "window_id": 12, "z_index": 7, "is_on_screen": True, "app_name": "app.exe",
         "bounds": {"x": 746, "y": 390, "width": 300, "height": 160}}
    level = logger.level; logger.setLevel(logging.CRITICAL)
    r = Runner(Stack([q]), "test"); r.expected = lambda t: True
    try:
        r.focus("Claude"); raise AssertionError("expected AssertionError")
    except AssertionError as e:
        assert '"Kérdés" (app.exe)' in str(e), e
    r = Runner(Stack([q]), "test"); r.focus("Claude")                      # act and look: a warning only
    assert r.covering(Stack([q]).call("list_windows", {})[0]["windows"]) == ['"Kérdés" (app.exe)']
    for other in ({**q, "z_index": 3}, {**q, "bounds": {"x": 2000, "y": 0, "width": 10, "height": 10}},
                  {**q, "is_on_screen": False}):
        r = Runner(Stack([other]), "test"); r.expected = lambda t: True; r.focus("Claude")   # below, apart, hidden
    logger.setLevel(level)
    # target-profiles: the file, the order of choice, the identity file on ssh, a misspelt name.
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "targets.yaml")
        open(f, "w", encoding="utf-8").write("default: box1\ntargets:\n  box1: {host: user@box-one, label: One}\n"
                                              "  box2: {host: 10.0.0.2, user: tester, identity: ~/.ssh/k, call_deadline: 2,"
                                              " alert_cmd: 'true', note: keep RDP open}\n")
        cfg = load_targets(f)
        assert choose_target(None, None, {}, cfg) == ("user@box-one", "box1")
        assert choose_target(None, None, {"DESKTAPE_HOST": "u@adhoc"}, cfg) == ("u@adhoc", None)
        env = {"DESKTAPE_HOST": "u@adhoc", "DESKTAPE_TARGET": "box2", "DESKTAPE_CALL_DEADLINE": "3"}
        assert choose_target(None, None, env, cfg) == ("tester@10.0.0.2", "box2")
        assert env["DESKTAPE_CALL_DEADLINE"] == "3" and env["DESKTAPE_ALERT_CMD"] == "true", env   # the environment wins
        assert choose_target("u@x", None, env, cfg) == ("u@x", None)
        ssh = Target("tester@10.0.0.2").mcp()[0]
        assert ssh[3:7] == ["-i", os.path.expanduser("~/.ssh/k"), "-o", "IdentitiesOnly=yes"] and ssh[7] == "tester@10.0.0.2", ssh
        SSH_OPTS.clear()
        for bad in ((None, "box3"), ("u@x", "box1")):
            try:
                choose_target(*bad, {}, cfg); raise AssertionError("expected ValueError")
            except ValueError as e:
                assert "box1, box2" in str(e) or "not both" in str(e), e
        open(f, "w", encoding="utf-8").write("targets:\n  b: {host: x, port: 22}\n")
        try:
            load_targets(f); raise AssertionError("expected ValueError")
        except ValueError as e:
            assert "port" in str(e), e
        assert choose_target(None, None, {}, load_targets(os.path.join(d, "none.yaml"))) == (DEFAULT_HOST, None)
        # driver-054 D4: one target on another driver; its client and its daemon use that release
        open(f, "w", encoding="utf-8").write("targets:\n  a: {host: u@new, os: windows, driver: 0.55.0}\n  b: {host: u@old}\n")
        load_targets(f); TARGET_OS.update({"u@new": "windows", "u@old": "windows"})     # no ssh to ask
        assert driver_pin("u@new") == "0.55.0" and driver_pin("u@old") == DRIVER_VERSION
        assert "0.55.0-x86_64-pc-windows-msvc" in Target("u@new").mcp()[0][-1], Target("u@new").mcp()
        assert f"{DRIVER_VERSION}-x86_64-pc-windows-msvc" in Target("u@old").mcp()[0][-1]
        TARGET_DRIVER.clear(); TARGET_OS.pop("u@new", None); TARGET_OS.pop("u@old", None)
        # a long-running panel sees an edited targets file: a pin added later, a pin removed later
        old_env, old_read = os.environ.get("DESKTAPE_TARGETS"), DRIVER_PINS_READ[0]
        os.environ["DESKTAPE_TARGETS"] = f
        try:
            open(f, "w", encoding="utf-8").write("targets:\n  a: {host: u@new}\n")
            load_targets(); assert driver_pin("u@new") == DRIVER_VERSION
            open(f, "w", encoding="utf-8").write("targets:\n  a: {host: u@new, driver: 0.55.0}\n")
            os.utime(f, (time.time() + 5, time.time() + 5))
            assert driver_pin("u@new") == "0.55.0", "a pin added after the start is seen"
            open(f, "w", encoding="utf-8").write("targets:\n  a: {host: u@new}\n")
            os.utime(f, (time.time() + 10, time.time() + 10))
            assert driver_pin("u@new") == DRIVER_VERSION, "a removed pin is gone"
        finally:
            if old_env is None:
                os.environ.pop("DESKTAPE_TARGETS", None)
            else:
                os.environ["DESKTAPE_TARGETS"] = old_env
            TARGET_DRIVER.clear(); DRIVER_PINS_READ[0] = old_read
        open(f, "w", encoding="utf-8").write("targets:\n  a: {host: u@new, tidy: hide}\n")
        try:
            load_targets(f); raise AssertionError("expected ValueError")
        except ValueError as e:
            assert "close, minimize" in str(e), e
        open(f, "w", encoding="utf-8").write("targets:\n  a: {host: u@new, tidy: minimize}\n")
        load_targets(f); assert TARGET_TIDY.pop("u@new") == "minimize"
        open(f, "w", encoding="utf-8").write("targets:\n  a: {host: u@new, driver: latest}\n")
        try:
            load_targets(f); raise AssertionError("expected ValueError")
        except ValueError as e:
            assert "like 0.55.0" in str(e), e
    # data-driven-import: variables, uploads, `into`, tables from a tree and from files, the comparison.
    vals, ups = parse_vars(["month=2026-11", f"f=@{os.path.abspath(__file__)}"])
    v = tape_values({"month": {"default": "x"}, "who": "me", "f": {"description": "file"}}, vals, ups)
    assert v["month"] == "2026-11" and v["who"] == "me" and v["f.local"] == os.path.abspath(__file__), v
    assert substitute({"type": {"text": "${month}/${who}"}}, v) == {"type": {"text": "2026-11/me"}}
    for bad in (lambda: substitute(["${nope}"], v), lambda: parse_vars(["x"]), lambda: parse_vars(["f=@/no/such"])):
        try:
            bad(); raise AssertionError("expected ValueError")
        except ValueError:
            pass
    tbl = ('- Window "List"\n  - Table "MainView"\n    - Header "Termék név"\n    - Header "Termék kód"\n'
           '    - Header "Bruttó ár"\n    - [1] ListItem "Sor 1" [value="Ceruza;GRPEN2B;134 Ft" actions=[invoke]]\n'
           '      - [2] DataItem "Bruttó ár sor 1" [value="134 Ft" actions=[invoke]]\n'
           '      - [3] DataItem "Termék kód sor 1" [value="GRPEN2B" actions=[invoke]]\n'
           '    - [4] ListItem "Sor 2" [value="Tűzőgép;TUZOGEP;1 295 Ft" actions=[invoke]]\n'
           '  - Table "Other"\n    - Header "Név"\n    - [5] ListItem "Sor 1" [value="a;b" actions=[invoke]]')
    t = [x for x in read_tables(tbl) if "Termék kód" in x["headers"]][0]
    assert t["rows"][0] == {"Bruttó ár": "134 Ft", "Termék kód": "GRPEN2B"} and t["rows"][1]["Bruttó ár"] == "1 295 Ft", t
    want = [{"Termék kód": "GRPEN2B", "Bruttó ár": "135"}, {"Termék kód": "TUZOGEP", "Bruttó ár": 1295.0},
            {"Termék kód": "NEW", "Bruttó ár": "1"}]
    assert compare_table(t, want, "Termék kód", {"Bruttó ár": "Bruttó ár"}) == \
        ["GRPEN2B Bruttó ár: file 135, grid 134 Ft", "NEW: not in the grid"]
    assert sendkeys_text("C:\\a (1)+b.xlsx") == "C:\\a {(}1{)}{+}b.xlsx" and SENDKEYS_NAMES["return"] == "{ENTER}"
    assert as_number("1 173,23 Ft") == 1173.23 and as_number("135") == 135 and as_number("db") is None
    with tempfile.TemporaryDirectory() as d:
        c = os.path.join(d, "a.csv"); open(c, "w", encoding="utf-8").write("Termék kód;Bruttó ár\nGRPEN2B;135\n")
        assert read_rows(c) == (["Termék kód", "Bruttó ár"], [{"Termék kód": "GRPEN2B", "Bruttó ár": "135"}])
        import zipfile
        x = os.path.join(d, "a.xlsx"); ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
        with zipfile.ZipFile(x, "w") as z:
            z.writestr("xl/sharedStrings.xml", f'<sst {ns}><si><t>Termék kód</t></si><si><t>Bruttó ár</t></si><si><t>GRPEN2B</t></si></sst>')
            z.writestr("xl/worksheets/sheet1.xml", f'<worksheet {ns}><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c>'
                       '<c r="B1" t="s"><v>1</v></c></row><row r="2"><c r="A2" t="s"><v>2</v></c><c r="B2"><v>135</v></c></row>'
                       '</sheetData></worksheet>')
        assert read_rows(x) == (["Termék kód", "Bruttó ár"], [{"Termék kód": "GRPEN2B", "Bruttó ár": "135"}])

    class Front:
        def call(self, tool, args, secret=False, timeout=None):
            if tool == "list_windows":
                return {"windows": [{"title": "Megnyitás", "app_name": "prog.exe", "z_index": 8, "is_on_screen": True},
                                    {"title": "Cua.AgentCursorOverlay.default", "app_name": "cua-driver.exe", "z_index": 9,
                                     "is_on_screen": True}]}, ""
            raise AssertionError(f"{tool} must not be called")
    r = Runner(Front(), "test")
    r.check_front("Megnyitás")                                                   # the overlay does not count
    try:
        r.check_front("Fájl megnyitása"); raise AssertionError("expected AssertionError")
    except AssertionError as e:
        assert '"Megnyitás" (prog.exe)' in str(e) and "nothing was sent" in str(e), e
    # step-outcome-check: outcomes, the program's failures, unplanned windows, plain sentences.
    assert failure_word("Hiba történt a mentéskor", FAILURE_WORDS) == "hiba"
    assert failure_word("0 db hibás sor", FAILURE_WORDS) is None and failure_word("File not found.", FAILURE_WORDS)
    assert failure_word("Import error count: 0", FAILURE_WORDS, ["error count: 0"]) is None

    class Prog:                         # a program: windows with their own trees; a click runs the test's script
        def __init__(self, main, script=None):
            self.wins = {1: ("Main", main)}; self.script = script or {}
        def call(self, tool, args, secret=False, timeout=None):
            if tool == "list_windows":
                return {"windows": [{"title": t, "pid": 7, "window_id": i, "app_name": "prog.exe", "is_on_screen": True,
                                     "z_index": i, "bounds": {"width": 900 if i == 1 else 300, "height": 600}}
                                    for i, (t, _) in self.wins.items()]}, ""
            if tool == "get_window_state":
                tree = self.wins[args["window_id"]][1]
                els = [{"label": m.group(2), "role": m.group(1), "element_token": m.group(2), "element_index": 0}
                       for m in (re.search(r'\] (\w+) "([^"]*)"', l) for l in tree.splitlines()) if m]
                return {"elements": els}, tree
            if tool == "click":
                self.script.get(args["element_token"], lambda p: None)(self)
            return {}, "ok"
    main = ('- Window "Main"\n  - [1] Button "Browse" [actions=[invoke]]\n  - [2] Button "Import" [actions=[invoke]]\n'
            '  - [3] MenuItem "Hibajelentés" [actions=[invoke]]\n  - [4] Edit "Import fájl" [actions=[set_value]]\n'
            '  - [5] ComboBox "Azonosító oszlop" [actions=[expand]]')
    def run(script, step, planned=None):
        r = Runner(Prog(main, script), "test"); r.focus("Main"); r.planned = planned
        t0 = time.time()
        try:
            r.step(step)
            return None, time.time() - t0
        except AssertionError as e:
            return e, time.time() - t0
    open_dlg = lambda p: p.wins.__setitem__(9, ("Megnyitás", '- Window "Megnyitás"\n  - [1] Button "Mégse" [actions=[invoke]]'))
    e, _ = run({"Browse": open_dlg}, {"click": {"label": "Browse", "expect": {"opens": "Megnyitás"}}})
    assert e is None, e
    e, t = run({}, {"click": {"label": "Browse", "expect": {"opens": "Megnyitás", "timeout": 0.5}}})
    assert isinstance(e, OutcomeFailed) and "after clicking 'Browse': the window 'Megnyitás' did not open" in str(e), e
    class Elsewhere(Prog):                 # Electron: the file picker belongs to another process
        def call(self, tool, args, secret=False, timeout=None):
            sc, t = super().call(tool, args, secret, timeout)
            if tool == "list_windows" and getattr(self, "picker", False):
                sc["windows"].append({"title": "Megnyitás", "pid": 99, "window_id": 50, "is_on_screen": True})
            return sc, t
    r = Runner(Elsewhere(main, {"Browse": lambda p: setattr(p, "picker", True)}), "test"); r.focus("Main")
    r.step({"click": {"label": "Browse", "expect": {"opens": "Megnyitás"}}})
    e, _ = run({"Browse": open_dlg}, {"click": "Browse"})                                    # D4, in act too
    assert "nobody planned opened: 'Megnyitás'" in str(e) and "its buttons: Mégse" in str(e), e
    e, _ = run({"Browse": open_dlg}, {"click": "Browse"}, planned=lambda t: t == "Megnyitás")
    assert e is None, e
    e, t = run({"Browse": lambda p: p.wins.__setitem__(8, ("Hiba", '- Window "Hiba"\n  - Text "A fájl nem található."\n'
                                                               '  - [1] Button "OK" [actions=[invoke]]'))},
               {"click": {"label": "Browse", "expect": {"opens": "Megnyitás", "timeout": 5}}})
    assert isinstance(e, ProgramFailure) and t < 2 and "said in 'Hiba': Hiba / A fájl nem található." in str(e), (e, t)
    with_line = lambda text: lambda p: p.wins.__setitem__(1, ("Main", main + f'\n  - Text "{text}"'))
    e, _ = run({"Import": with_line("Az importálás sikeresen befejeződött")},
               {"click": {"label": "Import", "expect": {"shows": "sikeresen befejeződött"}}})
    assert e is None, e                                       # the old "Hibajelentés" menu item is not a failure
    e, _ = run({"Import": with_line("Hiba: a 3. sor érvénytelen")}, {"click": {"label": "Import", "effect": "none"}})
    assert isinstance(e, ProgramFailure) and "now shows" in str(e) and "érvénytelen" in str(e), e
    # failure-lines-moved: text already on screen that a menu moves one level deeper is not a new failure line
    shown = main + '\n  - Text "Ezt nem lehet visszavonni"'
    menu = lambda p: p.wins.__setitem__(1, ("Main", main + '\n  - Group "Menu"\n    - Text "Ezt nem lehet visszavonni"'
                                                        '\n    - [6] MenuItem "Másolás" [actions=[invoke]]'))
    r = Runner(Prog(shown, {"Import": menu}), "test"); r.focus("Main")
    r.step({"click": {"label": "Import", "effect": "none"}})
    # typed-text-not-failure: the text a step typed is not a failure line; a real new failure line still is
    r = Runner(Prog(main), "test"); r.focus("Main")
    before = r.before_action({})
    r.cua.wins[1] = ("Main", main.replace('Edit "Import fájl" [actions', 'Edit "Import fájl" [value="Ezt nem lehet visszavonni" actions'))
    r.dirty = True
    r.after_action("typing 'Ezt nem lehet visszavonni'", None, before, typed="Ezt nem lehet visszavonni")
    r.cua.wins[1] = ("Main", r.cua.wins[1][1] + '\n  - Text "Hiba: érvénytelen érték"')
    try:
        r.after_action("typing 'Ezt nem lehet visszavonni'", None, before, typed="Ezt nem lehet visszavonni")
        raise AssertionError("expected ProgramFailure")
    except ProgramFailure as e:
        assert "érvénytelen" in str(e), e
    result = lambda p: p.wins.__setitem__(8, ("Információ", '- Window "Információ"\n  - Text "Az importálás sikeresen befejeződött"'))
    e, _ = run({"Import": result}, {"click": {"label": "Import", "expect": {"shows": "sikeresen befejeződött"}}})
    assert e is None, e                                       # the result box carries the outcome: planned by it
    closes = {"label": "Browse", "expect": {"closes": "Megnyitás", "timeout": 0.5}}
    r = Runner(Prog(main), "test"); r.focus("Main"); open_dlg(r.cua); r.baseline.add(9); r.planned = lambda t: True
    try:
        r.step({"click": closes}); raise AssertionError("expected OutcomeFailed")
    except OutcomeFailed as e:
        assert "the window 'Megnyitás' is still open" in str(e), e
    e, _ = run({"Browse": lambda p: p.wins.__setitem__(1, ("Main", main.replace('Edit "Import fájl"', 'Edit "Import fájl" [value="C:\\in\\a.xlsx"]')))},
               {"click": {"label": "Browse", "expect": {"value": {"label": "Import fájl", "contains": "a.xlsx"}}}})
    assert e is None, e
    off = main.replace('[2] Button "Import" [actions=[invoke]]', 'Button "Import"')
    r = Runner(Prog(off, {"Browse": lambda p: p.wins.__setitem__(1, ("Main", main))}), "test"); r.focus("Main")
    r.step({"click": {"label": "Browse", "expect": {"enabled": {"label": "Import", "role": "Button"}}}})
    r = Runner(Prog(off), "test"); r.focus("Main")
    try:
        r.step({"click": {"label": "Browse", "expect": {"enabled": "Import", "timeout": 0.4}}}); raise AssertionError("expected")
    except OutcomeFailed as e:
        assert "'Import' is still disabled" in str(e), e
    off55 = main.replace('[2] Button "Import" [actions=[invoke]]', '[2] Button "Import" [enabled=false actions=[invoke]]')
    r = Runner(Prog(off55), "test"); r.focus("Main")         # driver-054: 0.47.20+ lists a disabled control's actions
    try:
        r.step({"click": {"label": "Browse", "expect": {"enabled": "Import", "timeout": 0.4}}}); raise AssertionError("expected")
    except OutcomeFailed as e:
        assert "'Import' is still disabled" in str(e), e
    e, _ = run({}, {"click": {"label": "Browse", "expect": {"filled": {"label": "Azonosító oszlop"}, "timeout": 0.4}}})
    assert "'Azonosító oszlop' stayed empty" in str(e), e
    e, _ = run({"Browse": lambda p: p.wins.__setitem__(1, ("Main", main + '\n    - [6] ListItem "Termék kód" [actions=[select]]'))},
               {"click": {"label": "Browse", "expect": {"filled": {"label": "Azonosító oszlop"}}}})
    assert e is None, e
    ex = load_targets(os.path.join(HERE, "targets.example.yaml"))
    assert ex["default"] in ex["targets"] and all("example" in ssh_host(t) or t["host"] == "local"
                                                  for t in ex["targets"].values()), ex
    real = load_map("claude-desktop-win")
    for name in sorted(os.listdir(os.path.join(HERE, "tapes"))):   # every bundled tape resolves on its map
        if name.endswith((".yaml", ".yml")):
            tape = yaml.safe_load(open(os.path.join(HERE, "tapes", name), encoding="utf-8"))
            m = load_map(tape.get("map"))
            check_tape_deny(resolve_all(tape["steps"], m), deny_entries(m))
            check_selectors(resolve_all(tape["steps"], m))
    assert real["window"] == "Claude"
    tabs2 = [{"label": "Ügyfelek listája (11)", "role": "TabItem", "element_index": 1}]
    assert len(select(tabs2, "", label="Ügyfelek listája*")) == 1 and not select(tabs2, "", label="Ügyfelek listája")
    # of two grids with the same columns, the one on screen is read (a closed list's grid stays in the tree)
    ta = {"headers": ["Termék kód"], "rows": [{"Termék kód": "OLD"}], "row_index": [295]}
    tb = {"headers": ["Termék kód"], "rows": [{"Termék kód": "A4DOSSZIE"}], "row_index": [34]}
    els = [{"role": "ListItem", "element_index": 295, "frame": {"x": -1910, "y": -434, "w": 1886, "h": 24}},
           {"role": "ListItem", "element_index": 34, "frame": {"x": 6, "y": 370, "w": 1886, "h": 24}}]
    assert on_screen_table([ta, tb], els, {"x": -10, "y": -10, "width": 1940, "height": 1040}) is tb
    assert on_screen_table([tb], [], {}) is tb and on_screen_table([], [], {}) is None
    # record-liveness: a recording that grows is alive; one that stops, or never appears, is dead; a failed probe is not
    class SizeTarget:
        mac = False
        def __init__(self, sizes):
            self.sizes = list(sizes)
        def size(self, path):
            v = self.sizes.pop(0)
            if isinstance(v, Exception):
                raise v
            return v
    clock = [1000.0]
    lv = Liveness(SizeTarget([10, 20, RuntimeError("ssh"), 20]), "C:\\rec\\recording.mp4", every=60, clock=lambda: clock[0])
    assert lv.check() is None                       # not due yet: no probe
    for t, want in ((1060, None), (1120, None), (1180, None), (1240, "stopped")):
        clock[0] = t
        got = lv.check()
        assert (got is None) if want is None else (want in got), (t, got)
    assert lv.summary()["bytes_seen"] == 20 and lv.summary()["dead"].startswith("recording stopped growing at ")
    assert time.strftime("%H:%M:%S", time.localtime(1120)) in lv.dead, lv.dead     # the time it last grew
    clock[0] = 1300
    assert lv.check() == lv.dead                    # dead stays dead
    clock[0] = 0.0
    lv = Liveness(SizeTarget([None, 50, None]), "/Users/x/rec/recording.mp4", every=60, clock=lambda: clock[0])
    clock[0] = 60
    assert lv.check() is None                       # not there yet: a warning, not a verdict
    clock[0] = 120
    assert lv.check() is None                       # seen
    clock[0] = 180
    assert "no file at /Users/x/rec/recording.mp4" in lv.check()       # seen, then gone: dead
    said = "✅ Recording started -> C:\\r\n\n⚠️ Video capture failed (per-turn JSON+screenshot still running):\nffmpeg not found"
    assert capture_failed(said).startswith("Video capture failed") and "ffmpeg not found" in capture_failed(said)
    assert capture_failed("✅ Recording started -> /Users/me/r") is None and capture_failed(None) is None
    # ffmpeg on Windows: winget's link first, then the PATH, then any version's package folder
    assert find_ffmpeg_win(exists=lambda p: False, which=lambda x: None,
                           glob_=lambda g: ["C:/p/Gyan.FFmpeg_x/ffmpeg-9.0.1-full_build/bin/ffmpeg.exe",
                                            "C:/p/Gyan.FFmpeg_x/ffmpeg-9.0.2-full_build/bin/ffmpeg.exe"]).endswith(
        "9.0.2-full_build/bin/ffmpeg.exe")
    assert find_ffmpeg_win(exists=lambda p: False, which=lambda x: "C:/bin/ffmpeg.exe", glob_=lambda g: []) == "C:/bin/ffmpeg.exe"
    assert find_ffmpeg_win(exists=lambda p: False, which=lambda x: None, glob_=lambda g: []) is None
    pk = "C:\\Users\\u\\AppData\\Local\\Microsoft\\WinGet\\Packages\\Gyan.FFmpeg_x\\ffmpeg-9.0.%d-full_build\\bin\\ffmpeg.exe"
    for out, want in (("C:\\Users\\u\\AppData\\Local\\Microsoft\\WinGet\\Links\\ffmpeg.exe\r\n", True), ("\r\n", False),
                      (f"{pk % 1}\r\n{pk % 2}\r\nC:\\x\\Links\\ffmpeg.exe\r\n", "9.0.2")):
        tt = Target.__new__(Target)
        tt.host, tt.local, tt.mac, tt.opts = "ff@win", False, False, []
        tt.sh = lambda cmd, out=out: subprocess.CompletedProcess(cmd, 0, out, "")
        FFMPEGS.pop("ff@win", None)
        got = tt.ffmpeg()
        assert (want in got) if isinstance(want, str) else (bool(got) is want), (out, got)
    FFMPEGS.pop("ff@win", None)
    # the size on each system, from what its shell prints
    for mac, out, want in ((False, "12345\r\n", 12345), (False, "\r\n", None), (True, "678\n", 678), (True, "", None)):
        tt = Target.__new__(Target)
        tt.host, tt.local, tt.mac, tt.opts = "user@example", False, mac, []
        seen = []
        tt.sh = lambda cmd, out=out, seen=seen: (seen.append(cmd), subprocess.CompletedProcess(cmd, 0, out, ""))[1]
        assert tt.size("C:\\r\\recording.mp4" if not mac else "/r/recording.mp4") == want, (mac, out)
        assert ("stat -f %z" in seen[0]) if mac else ("%~zI" in seen[0]), seen
    # the check after the last step survives a last click that closed the tape's window
    class LastGone(Runner):
        def __init__(self, err):
            Runner.__init__(self, None, "test")
            self.title, self.err = "Fájl megnyitása", err
        def check_dialogs(self):
            raise RuntimeError(self.err)
    last_dialog_check(LastGone("get_window_state failed: No window with window_id 525406 exists"))
    try:
        last_dialog_check(LastGone("the driver is gone"))
        raise AssertionError("another failure must still fail")
    except RuntimeError:
        pass
    assert ("ShellExperienceHost.exe", None) in SHELL_WINDOWS
    # settle-wait after a click that closed its own window returns instead of failing the step
    class Gone(Runner):
        def __init__(self, err):
            Runner.__init__(self, None, "test")
            self.win, self.title, self.patience, self.err = {"pid": 1, "window_id": 5}, "Ügyfél - X", 30, err
        def snapshot(self):
            raise RuntimeError(self.err)
    Gone("get_window_state failed: No window with window_id 5 exists").settle()
    try:
        Gone("get_window_state failed: the driver is gone").settle()
        raise AssertionError("another read failure must still fail the step")
    except RuntimeError:
        pass
    # a scroll must aim at the grid being read: hidden rows off screen and a second grid below do not count
    fr = lambda x, y, w=1886: {"role": "ListItem", "frame": {"x": x, "y": y, "w": w, "h": 24}}
    g = [fr(6, 370 + 24 * i) for i in range(10)] + [fr(11, 711, 1898), fr(11, 735, 1898)] + \
        [fr(-1910, -434 + 24 * i) for i in range(10)]
    got = first_grid_rows(g, {"x": -10, "y": -10, "width": 1940, "height": 1040})
    assert len(got) == 10 and got[5]["frame"]["y"] == 490
    # tolerant-replay D1: the repair model's proposal is validated and run like a hand-written step, then written back
    class Rep(Runner):
        def __init__(self, labels):
            Runner.__init__(self, None, "test")
            self.win, self.title, self.ran = {"pid": 1}, "W", []
            self.labels = labels
        def snapshot(self):
            self.elements = [{"label": l, "role": "Button", "element_index": i} for i, l in enumerate(self.labels)]
            self.tree = "\n".join(f'- [{i}] Button "{l}"' for i, l in enumerate(self.labels))
        def step(self, st):
            self.ran.append(st)
    rp, logged = Rep(["Mentés és bezárás", "Mégse"]), []
    rp.repair_fn = lambda prompt: {"found": True, "label": "Mentés és bezárás", "role": "Button", "prefix": False, "reason": "renamed"}
    new = try_repair(rp, {"click": {"label": "Mentés", "role": "Button", "foreground": True}}, "form.save",
                     RuntimeError("click: 'Mentés' not found (enabled)"), "fake", logged.append)
    assert new == {"click": {"foreground": True, "label": "Mentés és bezárás", "role": "Button"}} and rp.ran == [new]
    assert rp.model_calls == 1 and logged[0]["tool"] == "repair_model"
    rp.repair_fn = lambda prompt: {"found": False, "label": "", "role": "", "prefix": False, "reason": "none"}
    assert try_repair(rp, {"click": {"label": "X"}}, None, RuntimeError("not found"), "fake", logged.append) is None
    rp.labels = ["Mentés", "Mentés"]
    rp.repair_fn = lambda prompt: {"found": True, "label": "Mentés", "role": "Button", "prefix": False, "reason": "two"}
    assert try_repair(rp, {"click": {"label": "X"}}, None, RuntimeError("not found"), "fake", logged.append) is None
    assert try_repair(rp, {"click": {"label": "X"}}, None, RuntimeError("the window did not close"), "fake", logged.append) is None
    with tempfile.TemporaryDirectory() as d:
        mp = os.path.join(d, "m.yaml")
        open(mp, "w", encoding="utf-8").write("name: m\nelements:\n  form.save:   { label: \"Mentés\", role: Button }\n  other: { label: x }\n")
        write_back({"name": "t"}, mp, "form.save", 3, {"click": "@form.save"}, new, d)
        m = yaml.safe_load(open(mp, encoding="utf-8"))
        assert m["elements"]["form.save"] == {"label": "Mentés és bezárás", "role": "Button"} and m["elements"]["other"] == {"label": "x"}
        out = write_back({"name": "t"}, None, None, 4, {"click": {"label": "Mentés"}}, new, d)
        assert yaml.safe_load(open(out, encoding="utf-8"))[0]["step"] == 4
    assert "value=…" in repair_prompt({"type": "x"}, "W", '- [1] Edit "Jelszó" value="titok"') and "titok" not in \
        repair_prompt({"type": "x"}, "W", '- [1] Edit "Jelszó" value="titok"')
    # tolerant-replay D3: a window with only a close control is a toast; one with a real choice is not
    toast = ('- Window "Claude"\n  - [1] Window "Plugin removed."\n    - [2] Text "Plugin removed."\n'
             '    - [3] Button "Close"\n  - [4] Button "New"')
    assert is_toast(toast, "Plugin removed.") and not is_toast(toast.replace('"Close"', '"Undo"'), "Plugin removed.")
    warn = '- Window "W"\n  - [1] Window "Figyelmeztetés"\n    - [2] Button "OK"\n    - [3] Button "Bezárás"'
    assert not is_toast(warn, "Figyelmeztetés")      # OK is a choice: the serial-number warning must stop a run
    # tolerant-replay D2: settle returns once two reads agree, and goes on (does not fail) when they never do
    class Settle(Runner):
        def __init__(self, frames):
            Runner.__init__(self, None, "test")
            self.frames, self.win, self.patience, self.reads = list(frames), {"pid": 1}, 30.0, 0
        def snapshot(self):
            self.reads += 1
            f = self.frames.pop(0) if len(self.frames) > 1 else self.frames[0]
            self.elements, self.busy = [{"role": "Button", "label": l} for l in f], False
    sleep, time.sleep = time.sleep, lambda _: None
    try:
        st = Settle([["a"], ["a", "b"], ["a", "b"], ["c"]]); st.settle()
        assert st.reads == 3, st.reads
    finally:
        time.sleep = sleep
    # prompt-answers: an answer fires once in the middle of a wait, a missing one changes nothing, bad ones stop early
    class FakeR(Runner):
        def __init__(self, frames):
            Runner.__init__(self, None, "test")
            self.frames, self.ran, self.win, self.t_rec = list(frames), [], {"pid": 1}, None
        def snapshot(self):
            self.elements = [{"label": l, "role": "Button", "element_index": i} for i, l in
                             enumerate(self.frames.pop(0) if len(self.frames) > 1 else self.frames[0])]
            self.tree, self.busy = "", False
        def step(self, st):
            self.ran.append(st)
    fr = FakeR([["Stop"], ["Stop", "A 2. tétel melyik?"], ["Stop", "A 2. tétel melyik?"], ["Stop"], []])
    fr.answers = [{"name": "q", "when": {"label": "A 2. tétel", "prefix": True}, "steps": [{"click": "x"}],
                   "once": True, "fired": False, "seen": False}]
    sleep, time.sleep = time.sleep, lambda _: None
    try:
        assert fr.wait_gone("Stop", "Button", timeout=5) and fr.ran == [{"click": "x"}] and len(fr.answered) == 1
        quiet = FakeR([["Stop"], []]); quiet.answers = [dict(fr.answers[0], fired=False, seen=False)]
        assert quiet.wait_gone("Stop", "Button", timeout=5) and quiet.ran == [] and quiet.answered == []
    finally:
        time.sleep = sleep
    ok = tape_answers({"answers": [{"when": {"label": "Kérdés", "prefix": True}, "steps": [{"click": {"label": "Igen"}}]}]},
                      None, {})
    assert ok[0]["name"] == "Kérdés" and ok[0]["once"]
    # map-answers: the map's answers come after the tape's; a tape answer of the same name wins; errors name the map
    card = {"name": "card", "when": {"label": "Auto-sync", "prefix": True}, "steps": [{"click": {"label": "Close"}}],
            "once": False}
    m = {"answers": [card]}
    both = with_map_answers(tape_answers({}, m, {}), m, {}, "app")
    assert [h["name"] for h in both] == ["card"] and not both[0]["once"], both
    mine = tape_answers({"answers": [dict(card, steps=[{"key": "Escape"}])]}, m, {})
    both = with_map_answers(mine, m, {}, "app")
    assert len(both) == 1 and both[0]["plan"][0][0] == {"key": "Escape"}, both
    try:
        with_map_answers([], {"answers": [{"when": "K", "steps": [{"click": "@nope"}]}]}, {}, "app")
        raise AssertionError("accepted a map answer naming a missing entry")
    except ValueError as e:
        assert "map 'app' answers" in str(e) and "@nope" in str(e), e
    try:
        with_map_answers([], {"answers": [{"when": "K"}]}, {}, "app")
        raise AssertionError("accepted a map answer without steps")
    except ValueError as e:
        assert "map 'app' answers[0]" in str(e), e
    for bad in ([{"when": {"label": "K"}}], [{"when": {}, "steps": [{"click": {"label": "x"}}]}],
                [{"when": "K", "steps": [{"click": {"label": "x"}}], "after": 3}], [{"when": "K", "steps": [{"click": {}}]}]):
        try:
            tape_answers({"answers": bad}, None, {})
            raise AssertionError(f"accepted {bad}")
        except ValueError:
            pass
    # target-pairing §2: the target accepts only the exact line, local-network and (since target-setup-guide) VPN
    # addresses only, and replaces its own earlier one
    raw = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes(range(32))
    blob = base64.b64encode(raw).decode()
    good = f'from="10.20.30.10,10.20.30.11",{PAIR_OPTS} ssh-ed25519 {blob} desktape-pair-box1@macmini'
    addrs, fp, comment = check_pair_line(good)
    assert addrs == ["10.20.30.10", "10.20.30.11"] and comment == "desktape-pair-box1@macmini" and fp.startswith("SHA256:")
    for bad in (good.replace("no-pty", "pty"), good.replace("10.20.30.11", "8.8.8.8"),
                good.replace("10.20.30.11", "100.128.0.1"), good + " extra", good.replace("ssh-ed25519", "ssh-rsa")):
        try:
            check_pair_line(bad)
            raise AssertionError(f"accepted {bad[:60]}")
        except ValueError:
            pass
    with tempfile.TemporaryDirectory() as d:
        ak = os.path.join(d, "authorized_keys")
        open(ak, "w").write("ssh-ed25519 AAAA owner@laptop\n")
        accept_pair(good, ak)
        _, _, _, replaced = accept_pair(good.replace("10.20.30.11", "10.20.30.12"), ak)
        lines = open(ak).read().splitlines()
        assert replaced == 1 and len(lines) == 2 and lines[0] == "ssh-ed25519 AAAA owner@laptop" and "10.20.30.12" in lines[1]
    # field-selectors: frames as measured on a DevExpress line dialog (2026-10-25); the quantity box has only a
    # runtime id, its caption „Me&nnyiség" is a separate layout item whose frame holds it
    fe = lambda i, role, label, x, y, w, h, **k: {"element_index": i, "role": role, "label": label, "enabled": True,
                                                   "frame": {"x": x, "y": y, "w": w, "h": h}, "actions": ["set_value"], **k}
    els = [fe(27, "ComboBox", "lookUpEditProductNameSearch", 650, 308, 520, 28),
           fe(41, "Pane", "4065688", 640, 518, 170, 28, value="1"), fe(42, "Edit", "5900722", 642, 520, 150, 24),
           fe(4, "Pane", "6621562", 960, 517, 160, 28, value="0 Ft"), fe(5, "Edit", "7538570", 962, 519, 140, 24),
           fe(49, "Pane", "Termék név", 530, 305, 649, 35, actions=["invoke"]),
           fe(63, "Pane", "Me&nnyiség", 539, 515, 278, 35, actions=["invoke"]),
           fe(67, "Pane", "Eg&ységár", 841, 514, 288, 35, actions=["invoke"]),
           fe(61, "Pane", "Alapadatok", 526, 500, 866, 168, actions=["invoke"])]
    tree = ("- Window \"Tétel\"\n  - [27] ComboBox [id=lookUpEditProductNameSearch actions=[set_value]]\n"
            "  - [41] Pane [value=\"1\" id=4065688 actions=[set_value]]\n")
    assert [e["element_index"] for e in select(els, tree, field="Mennyiség")] == [41, 42]
    assert [e["element_index"] for e in select(els, tree, field="Egységár", role="Edit")] == [5]
    assert [e["element_index"] for e in select(els, tree, field="Termék név")] == [27]
    assert select(els, tree, field="Nincs ilyen") == []
    els.append(fe(43, "Button", "Megnyitás", 1120, 309, 20, 24, actions=["invoke"]))
    assert [e["element_index"] for e in select(els, tree, field="Termék név", role="Button")] == [43]
    assert [e["element_index"] for e in select(els, tree, field="Termék név")] == [27]     # no role: inputs only
    tabs = [fe(493, "TabItem", "Termékek listája (21)", 160, 190, 150, 20, actions=["select"]),
            fe(494, "Button", "Bezárás", 290, 193, 14, 14, actions=["invoke"]),
            fe(495, "TabItem", "Bejövő szállítólevelek listája (2)", 320, 190, 190, 20, actions=["select"]),
            fe(496, "Button", "Bezárás", 490, 193, 14, 14, actions=["invoke"])]
    assert [e["element_index"] for e in select(tabs, "", field="Bejövő szállítólevelek listája", prefix=True,
                                               role="Button")] == [496]                    # that tab's own close
    assert [e["element_index"] for e in select(els, tree, id="lookUpEditProductNameSearch")] == [27]
    assert select(els, tree, id="lookUpEdit") == []                   # whole ids only
    assert spaces("14\u00a0040 Ft") == "14 040 Ft"
    assert caption_text("&Cikkszám:") == "Cikkszám" and sel_name({"field": "Mennyiség"}) == "field Mennyiség"
    rr = Runner.__new__(Runner)
    rr.elements, rr.tree = els, tree
    seq = iter([([], "⚠️ PARTIAL TREE: …"), ([], "⚠️ PARTIAL TREE: …"), (els, tree)])
    def fake_snap(self=rr):
        self.elements, self.tree = next(seq)
        self.busy = not self.elements and "PARTIAL TREE" in self.tree
    rr.snapshot, rr.title = fake_snap, "W"
    assert rr.wait_for(None, field="Mennyiség", timeout=0.0)["element_index"] == 41     # waited through busy reads
    seq = iter([([], "⚠️ PARTIAL TREE: …")] * 200)
    old = BUSY_WAIT
    globals()["BUSY_WAIT"] = 0.5
    assert rr.wait_gone(None, field="Mennyiség", timeout=0.0) is False                 # an empty busy tree is not gone
    globals()["BUSY_WAIT"] = old
    rr.elements, rr.tree = els, tree
    assert rr.find(None, field="Mennyiség", nth=2)["element_index"] == 42
    assert rr.find(None, id="4065688")["element_index"] == 41          # a runtime id is an id too, if unstable
    check_selectors([({"expect": {"file": "%TEMP%\\x.json", "timeout": 600}}, None), ({"expect": {"text": "Kész"}}, None)])
    for bad in ({"click": {"foreground": True}}, {"set": {"value": 1}}, {"expect": {"timeout": 3}}):
        try:
            check_selectors([(bad, None)])
            raise AssertionError(f"accepted {bad}")
        except ValueError:
            pass
    check_selectors([({"click": {"id": "textEditCode"}}, None), ({"set": {"field": "Mennyiség", "value": 3}}, None)])
    check_tape_deny([({"click": {"id": "textEditCode"}}, None)], deny_entries({"deny": [{"label": "Delete"}]}))
    # review fixes 2026-10-25: a number only when the whole cell is one; a code or a name stays text
    assert as_number("1 190 Ft") == 1190 and as_number("106,38 Ft") == 106.38 and as_number("1.190,50") == 1190.5
    assert as_number("1,190.50") == 1190.5 and as_number("-12 Ft") == -12 and as_number("5 db") == 5
    assert as_number("Alma 1kg") is None and as_number("A-1") is None and as_number("0012") is None
    assert compare_table({"rows": [{"Kód": "X", "Név": "Körte 1kg"}]}, [{"Kód": "X", "Név": "Alma 1kg"}], "Kód",
                         {"Név": "Név"}) == ["X Név: file Alma 1kg, grid Körte 1kg"]
    # `@` is a map reference only where a selector goes; YAML numbers become text, a typed one must be quoted
    assert resolve({"type": "@gmail.com"}, None) == ({"type": "@gmail.com"}, None)
    assert resolve({"click": 7}, None) == ({"click": "7"}, None)
    assert resolve({"expect": {"text": 2026}}, None)[0] == {"expect": {"text": "2026"}}
    for bad in ({"type": 1234}, {"type": {"text": 83}}):
        try:
            resolve(bad, None)
            raise AssertionError(f"accepted {bad}")
        except ValueError:
            pass
    # row-loop: one block per row, ${row.<column>} filled, the outer ${var} kept for later
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "sorok.csv")
        open(f, "w", encoding="utf-8").write("Termék kód;Mennyiség;Nettó egységár\nPENB;50;96\nHFESTEK;12;83\n")
        out = expand_each([{"focus": "W"}, {"each": {"file": "${sorok}", "steps": [
            {"type": "${row.Termék kód}"}, {"set": {"field": "Mennyiség", "value": "${row.Mennyiség}"}}]}},
            {"type": "${szam}"}], {"sorok": f})
        assert out == [{"focus": "W"}, {"type": "PENB"}, {"set": {"field": "Mennyiség", "value": "50"}},
                       {"type": "HFESTEK"}, {"set": {"field": "Mennyiség", "value": "12"}}, {"type": "${szam}"}], out
        for bad in ([{"each": {"file": f, "steps": [{"type": "${row.Nincs}"}]}}],
                    [{"type": "${row.Mennyiség}"}],
                    [{"each": {"file": f, "steps": [{"each": {"file": f, "steps": []}}]}}]):
            try:
                expand_each(bad, {})
                raise AssertionError(f"accepted {bad}")
            except ValueError:
                pass
    # a secret's substituted value never reaches repair.md
    with tempfile.TemporaryDirectory() as d:
        body = open(repair_bundle(os.path.join(d, "r.md"), "t", 0, {"type": {"text": "${pw}", "secret": True}},
                                  {"type": {"text": "hunter2", "secret": True}}, None, "x", ""), encoding="utf-8").read()
        assert "hunter2" not in body and "<redacted>" in body, body
    assert RUNS == default_runs()
    assert default_runs({"DESKTAPE_RUNS": "/x/r"}, "/y") == "/x/r"          # agent-efficiency D2
    assert default_runs({}, HERE) == os.path.join(HERE, "runs") == default_runs({}, os.path.join(HERE, "tapes"))
    assert default_runs({}, "/work/proj") == os.path.join(os.path.abspath("/work/proj"), "desktape-runs")
    # claude-plugin: doctor names what is missing with the command for this OS, and installs nothing
    rows = doctor_report(local=True, video=True, which=lambda x: None, exists=lambda p: False, platform="win32")
    bad = {p: d for ok, p, d in rows if not ok}
    assert set(bad) == {"uv", f"Cua Driver {DRIVER_VERSION}", "ffmpeg"}, bad
    assert bad["uv"].startswith("winget install --id astral-sh.uv") and "windows-setup.md" in bad[f"Cua Driver {DRIVER_VERSION}"]
    rows = doctor_report(local=True, which=lambda x: "/usr/bin/" + x, exists=lambda p: True, platform="linux")
    assert [p for ok, p, _ in rows if not ok] == ["Windows or macOS"], rows
    rows = doctor_report(which=lambda x: "/bin/" + x, platform="darwin")
    assert all(ok for ok, _, _ in rows) and {p for _, p, _ in rows} == {"Python 3.9+", "PyYAML", "uv", "ssh client"}, rows
    assert doctor_report(which=lambda x: None, exists=lambda p: False, platform="darwin")[2][2] == "brew install uv"
    ok, _, said = doctor_report(which=lambda x: None, exists=lambda p: p.endswith(os.path.join(".local", "bin", "uv.exe")),
                                platform="win32")[2]
    assert ok and "not on this shell's PATH" in said, said
    # install-cold-read: doctor says what it did not check, and a dead end names the way on
    assert doctor_verdict([], True) == "everything is in place"
    said = doctor_verdict([], False)
    assert "no target was checked" in said and "doctor --target NAME" in said and "pair NAME --os windows" in said, said
    assert doctor_verdict(["uv"], False).startswith("1 missing"), doctor_verdict(["uv"], False)
    class _NoDriver:
        def call(self, tool, args, secret=False, timeout=None):
            raise RuntimeError("no daemon")
    class _Driver:
        def call(self, tool, args, secret=False, timeout=None):
            return ({"windows": []}, "") if tool == "list_windows" else ({}, "")
    level = logger.level; logger.setLevel(logging.CRITICAL)
    try:
        [(ok, piece, said)] = doctor_target_driver("fake", mac=True, cua=_NoDriver())
        assert not ok and piece == "Cua Driver on fake" and "macos-setup.md" in said and "pair NAME --check" in said, said
        assert doctor_target_driver("fake", cua=_Driver()) == [(True, "Cua Driver on fake", "answers (0 windows)")]
        _Driver.version = driver_version(DRIVER_VERSION)          # driver-054 1.4: the version found is named
        assert doctor_target_driver("fake", cua=_Driver()) == [
            (True, "Cua Driver on fake", f"answers (0 windows), version {DRIVER_VERSION}")]
        _Driver.version = (0, 34, 1)
        [(ok, _, said)] = doctor_target_driver("fake", mac=True, cua=_Driver())
        assert ok and f"version 0.34.1, not the pinned {DRIVER_VERSION}" in said and "macos-setup.md" in said, said
    finally:
        logger.setLevel(level)
    ok, _, said = doctor_report(which=lambda x: None, exists=lambda p: p.endswith(os.path.join("WinGet", "Links", "uv.exe")),
                                platform="win32")[2]
    assert ok and "not on this shell's PATH" in said, said
    assert "| sh" not in doctor_report(which=lambda x: None, exists=lambda p: False, platform="linux")[2][2]
    _, _, said = doctor_report(local=True, which=lambda x: "/usr/bin/" + x, exists=lambda p: True, platform="linux")[-1]
    assert "without --local" in said and "doctor --target NAME" in said, said
    selftest_macos()
    selftest_tidy()
    selftest_record()
    selftest_pairing()
    selftest_person_cursor()
    selftest_mac_file_dialog()
    selftest_knowledge()
    selftest_booking_panel()
    selftest_fast_box_use()
    selftest_click_offscreen()
    selftest_run_level()
    selftest_browser_page()
    selftest_win_home()
    selftest_linux_target()
    selftest_chrome_profile()
    selftest_panel_audit()
    for cmd in ("run", "look", "act", "lock", "unlock", "targets", "doctor", "status", "tidy", "record", "pair", "unpair",
                "knowledge", "book", "unbook", "handover", "bookings", "panel", "find", "grant", "wait"):
        r = subprocess.run([sys.executable, os.path.abspath(__file__), cmd, "--help"], capture_output=True, text=True)
        assert r.returncode == 0, f"{cmd} --help: {r.stderr.strip()[-300:]}"     # a clashing option breaks only at run time
    selftest_find()
    selftest_agent_efficiency()
    selftest_act_steps()
    selftest_form_replay()
    print("selftest ok")


def selftest_form_replay():
    """form-replay: `settle: off` reads no window around acting steps but still stops on a new window (D1);
    anchored click points (D2); `click_wait` (D3); the load-time checks (D4)."""
    # D4: refused before any tool call
    ok_plan = [({"key": {"key": "x", "into": "Main", "os": True, "at": {"window": "centre", "dx": -120, "dy": 452}}}, None)]
    check_form_replay({"settle": "off", "click_wait": 1.5}, ok_plan)
    assert settle_off(yaml.safe_load("settle: off")) and not settle_off({}) and not settle_off({"settle": True})
    for tape, plan, want in (
            ({"settle": "sometimes"}, [], "settle is on or off"),
            ({"click_wait": -1}, [], "click_wait is a number"),
            ({}, [({"key": {"key": "x", "into": "Main", "os": True, "click_wait": "slow"}}, None)], "click_wait is a number"),
            ({}, [({"key": {"key": "x", "into": "Main", "at": {"window": "centre"}}}, None)], "os: true"),
            ({}, [({"key": {"key": "x", "into": "Main", "os": True, "at": {"window": "middle"}}}, None)], "centre, left or right"),
            ({}, [({"key": {"key": "x", "into": "Main", "os": True, "at": {"window": "left", "from": "Ok"}}}, None)], "either window"),
            ({}, [({"key": {"key": "x", "into": "Main", "os": True, "at": {"window": "left", "dx": "a"}}}, None)], "at.dx"),
            ({}, [({"key": {"key": "x", "into": "Main", "os": True, "at": {"window": "left", "dz": 1}}}, None)], "unknown fields")):
        try:
            check_form_replay(tape, plan); raise AssertionError(f"expected a refusal: {want}")
        except ValueError as e:
            assert want in str(e), (want, e)
    amap = {"elements": {"cap": {"label": "Bizonylatszám", "role": "Text"}}}
    st, _ = resolve({"key": {"key": "1", "into": "Main", "os": True, "at": {"from": "@cap", "dx": 140, "dy": 6}}}, amap)
    assert st["key"]["at"]["from"] == {"label": "Bizonylatszám", "role": "Text"}, st
    try:
        resolve({"key": {"key": "1", "into": "Main", "os": True, "at": {"from": "@nope"}}}, amap)
        raise AssertionError("expected KeyError")
    except KeyError as e:
        assert "@nope" in str(e), e

    class Fake:                      # a form window; a test can move it, resize it and add windows
        host, audit = "user@box", None
        def __init__(self):
            self.sent, self.wins = [], []
            self.bounds = {"x": 640, "y": 0, "width": 1280, "height": 1032}
        def call(self, tool, args, secret=False, timeout=None):
            self.sent.append(tool)
            if tool == "list_windows":
                return {"windows": [{"title": "Main", "pid": 7, "window_id": 11, "bounds": self.bounds,
                                     "is_on_screen": True}] + self.wins}, ""
            if tool == "get_window_state":
                return {"elements": [{"label": "Bizonylatszám", "role": "Text", "element_token": "c",
                                      "frame": {"x": 700, "y": 300, "w": 90, "h": 20}}]}, \
                       '- Window "Main"\n  - [1] Text "Bizonylatszám"'
            return {}, "ok"
    sent = []
    def fake_os_input(host, title, keys, audit=None, secret=False, at=None, file=None, hwnd=None, xy=None,
                      clip=None, wait=None):
        sent.append({"title": title, "keys": keys, "at": at, "hwnd": hwnd, "xy": xy, "wait": wait})
        return {"sent": True, "at": xy}
    real, level = globals()["os_input"], logger.level
    globals()["os_input"] = fake_os_input
    logger.setLevel(logging.ERROR)
    try:
        ok = expected_dialogs({}, None, [({"focus": "Main"}, None)])
        steps = [{"key": {"key": "{HOME}20261112", "into": "Main", "os": True, "at": [0.4, 452]}},
                 {"key": {"key": "{HOME}PI-1", "into": "Main", "os": True, "at": [0.5, 452]}}]
        reads = {}
        for quiet in (False, True):  # D1: the same two steps, with and without `settle: off`
            f = Fake(); r = Runner(f, "test"); r.expected = r.planned = ok; r.patience = 2.0; r.focus("Main")
            r.quiet, n = quiet, len(f.sent)
            for st in steps:
                r.step(st)
            reads[quiet] = f.sent[n:].count("get_window_state")
        assert reads[False] > 0 and reads[True] == 0, reads
        f.wins = [{"title": "Hibás adat", "pid": 7, "window_id": 12, "is_on_screen": True}]   # the program's message
        try:
            r.step(steps[0]); raise AssertionError("expected the new window to stop the run")
        except (AssertionError, OutcomeFailed) as e:
            assert "Hibás adat" in str(e), e
        # D2: a point from the window's centre lands at the same place on the form at two widths
        f = Fake(); r = Runner(f, "test"); r.focus("Main"); sent.clear()
        at = {"window": "centre", "dx": -120, "dy": 452}
        r.step({"key": {"key": "x", "into": "Main", "os": True, "at": at}})
        f.bounds = {"x": -8, "y": -8, "width": 1936, "height": 1048}
        r.step({"key": {"key": "x", "into": "Main", "os": True, "at": at}})
        assert [c["xy"] for c in sent] == [[1160, 452], [840, 444]] and sent[0]["hwnd"] == 11, sent
        assert r.anchored_point("Main", {"window": "left", "dx": 5, "dy": -20})[1:] == (-3, 1020)
        assert r.anchored_point("Main", {"window": "right", "dx": -5, "dy": 0})[1:] == (1923, -8)
        sent.clear()                 # from a caption's frame: one read, then the point beside it
        r.step({"key": {"key": "PI-1", "into": "Main", "os": True,
                        "at": {"from": {"label": "Bizonylatszám", "role": "Text"}, "dx": 140, "dy": 6}}})
        assert sent[-1]["xy"] == [840, 306], sent
        sent.clear()                 # a point outside the window: refused, nothing sent
        try:
            r.step({"key": {"key": "x", "into": "Main", "os": True, "at": {"window": "right", "dx": 50, "dy": 10}}})
            raise AssertionError("expected a refusal")
        except OutcomeFailed as e:
            assert "outside the window" in str(e) and not sent, (e, sent)
        # D3: the tape's click_wait, a step's own, the fraction form keeps its meaning
        sent.clear(); r.click_wait = 1.5
        r.step({"key": {"key": "x", "into": "Main", "os": True, "at": [0.5, 100]}})
        r.step({"key": {"key": "x", "into": "Main", "os": True, "at": at, "click_wait": 2}})
        assert [(c["at"], c["wait"]) for c in sent] == [([0.5, 100], 1.5), (None, 2)], sent
        def missed(*x, **k):
            return {"sent": False, "front": "Other"}
        globals()["os_input"] = missed
        try:
            r.step({"key": {"key": "x", "into": "Main", "os": True, "at": at}}); raise AssertionError("expected")
        except AssertionError as e:
            assert "nothing was clicked" in str(e) and "'Other'" in str(e), e
    finally:
        globals()["os_input"] = real
        logger.setLevel(level)


def selftest_act_steps():
    """act-several-steps: steps in order on one connection, the first failure stops the rest, --append takes what
    passed, --new prints the changes and leaves look's state."""
    global Cua, RUNS
    tree = '- Window "Main"\n  - [1] Button "Allow" [actions=[invoke]]\n  - [2] Button "Deny" [actions=[invoke]]'
    made = []

    class FakeCua:
        def __init__(self, host, audit_path, autostart=True):
            self.host, self.mac, self.acts, self.sent, self.on_blocked, self.tree = host, False, 0, [], None, tree
            self.audit = open(os.devnull, "w")
            made.append(self)
        def call(self, tool, args, secret=False, timeout=None):
            self.sent.append(tool)
            if tool not in READ_TOOLS:
                self.acts += 1
            if tool == "click":
                self.tree += '\n  - [3] Button "Undo" [actions=[invoke]]'
            if tool == "list_windows":
                return {"windows": [{"title": "Main", "pid": 7, "window_id": 1}]}, ""
            if tool == "get_window_state":
                return {"elements": [{"label": "Allow", "role": "Button", "element_token": "t"},
                                     {"label": "Deny", "role": "Button", "element_token": "u"}]}, self.tree
            return {}, "ok"
        def close(self):
            self.audit.close()
    assert act_steps_given(["click: Allow", "[{click: Deny}, {key: Enter}]"]) == \
        [{"click": "Allow"}, {"click": "Deny"}, {"key": "Enter"}]
    try:
        act_steps_given(["click: A", "just text"]); raise AssertionError("expected SystemExit")
    except SystemExit as e:
        assert "one key each" in str(e), e
    real, runs, level = Cua, RUNS, logger.level
    logger.setLevel(logging.CRITICAL)
    try:
        with tempfile.TemporaryDirectory() as d:
            Cua, RUNS = FakeCua, d
            tape = os.path.join(d, "t.yaml")
            open(tape, "w", encoding="utf-8").write("name: t\nsteps:\n")
            a = argparse.Namespace(host="user@box", window="Main", map=None, append=tape, new=True)
            items = [({"click": c}, {"click": {"label": c, "role": "Button", "effect": "none",
                                               **({"timeout": 0} if c == "Nope" else {})}}, None)
                     for c in ("Allow", "Nope", "Deny")]
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = act_steps(a, items, None, [])
            text = out.getvalue()
            assert rc == 1 and len(made) == 1 and made[0].sent.count("bring_to_front") == 1, (rc, made[0].sent)
            assert 'ok: {"click": "Allow"}' in text and "FAILED (step 2 of 3)" in text, text
            assert 'not run: {"click": "Deny"}' in text and "appended 1 step to" in text, text
            assert yaml.safe_load(open(tape, encoding="utf-8"))["steps"] == [{"click": "Allow"}], text
            assert made[0].sent.count("click") == 1, made[0].sent      # Deny never sent
            assert '# Main: ' in text and 'Button "Undo"' in text, text   # --new: the click's change
            state = os.path.join(d, ".look", "Main.txt")
            assert os.path.exists(state)
            again, _, _ = look_lines(made[0].tree, None, new=True, state=state)
            assert again == [], again                                   # a look --new after it: nothing new
    finally:
        Cua, RUNS = real, runs
        logger.setLevel(level)


def selftest_agent_efficiency():
    """agent-efficiency: the nearest labels in a not-found error (D1); one read of the screen before an action (D3)."""
    tree = ('- Window "Allow access?"\n  - [1] Button "Allow" [actions=[invoke]]\n'
            '  - [2] Button "Deny" [actions=[invoke]]\n  - [3] Text "Claude wants to use your files"\n'
            '  - [4] Button "Always allow" [actions=[invoke]]')
    near = nearest_labels(tree, "Allow once", "Button")
    assert near[0] == 'Button "Allow"' and 'Button "Always allow"' in near and len(near) <= 3, near
    assert nearest_labels(tree, "Mentés", "Button") == [] and nearest_labels(tree, None) == []

    class Fake:                      # counts the calls that may act, like Cua
        def __init__(self):
            self.sent, self.acts, self.tree = [], 0, tree
        def call(self, tool, args, secret=False, timeout=None):
            self.sent.append(tool)
            if tool not in READ_TOOLS:
                self.acts += 1
            if tool == "list_windows":
                return {"windows": [{"title": "Allow access?", "pid": 7, "window_id": 1}]}, ""
            if tool == "get_window_state":
                return {"elements": [{"label": "Allow", "role": "Button", "element_token": "t"},
                                     {"label": "Deny", "role": "Button", "element_token": "u"}]}, self.tree
            return {}, "ok"
    level = logger.level; logger.setLevel(logging.ERROR)
    try:
        f = Fake(); r = Runner(f, "test"); r.focus("Allow access?")
        r.step({"click": {"label": "Allow", "role": "Button", "effect": "none"}})
        assert f.sent[:f.sent.index("click")] == ["list_windows", "bring_to_front", "list_windows",
                                                   "get_window_state"], f.sent
        n = len(f.sent); r.window_list(keep=True)
        assert f.sent[n:] == ["list_windows"], f.sent          # read before the click: not used after it
        n = len(f.sent); r.window_list(keep=True); r.process_windows()
        assert f.sent[n:] == ["list_windows"], f.sent          # a poll (no keep) always reads again
        r.kept_windows = (r.kept_windows[0], (f.acts, time.time() - KEEP_FOR - 1))
        n = len(f.sent); r.window_list(keep=True)
        assert f.sent[n:] == ["list_windows"], f.sent          # too old
        try:
            r.step({"click": {"label": "Allow once", "role": "Button", "timeout": 0}})
            raise AssertionError("expected not found")
        except RuntimeError as e:
            assert "not found (enabled)" in str(e) and 'nearest: Button "Allow"' in str(e), e
        class NoCount(Fake):         # a test's fake without the counter: nothing is kept
            def __init__(self):
                super().__init__(); del self.acts
            def call(self, tool, args, secret=False, timeout=None):
                self.sent.append(tool)
                return Fake.call(type("X", (), {"acts": 0, "tree": tree, "sent": []})(), tool, args)
        f = NoCount(); r = Runner(f, "test"); r.focus("Allow access?")
        r.step({"click": {"label": "Allow", "role": "Button", "effect": "none"}})
        assert f.sent[:f.sent.index("click")].count("list_windows") == 4, f.sent
    finally:
        logger.setLevel(level)


def selftest_find():
    """find-moved-target: the key match, the saved address in every SSH command, the panel's search, the greeting."""
    import socket
    key, other = ("ssh-ed25519", "AAAAkey"), ("ssh-ed25519", "AAAAother")
    cfg = lambda h: {"hostname": "10.0.0.5", "port": "22220", "hostkeyalias": "box", "proxyjump": "none"}
    scans = {"10.0.0.5": set(), "10.0.0.6": {other}, "10.0.0.9": {key}}
    ip, keyname, tried = find_target("box", nets=["10.0.0.0/24"], sweep=lambda n, port: list(scans),
                                     scan=lambda a, port: scans[a], known=lambda k, port: {key} if k == "box" else set(),
                                     config=cfg)
    assert (ip, keyname, len(tried)) == ("10.0.0.9", "box", 3), (ip, keyname, tried)
    ip, _, _ = find_target("box", nets=[], sweep=lambda n, port: ["10.0.0.6"], scan=lambda a, port: {other},
                           known=lambda k, port: {key}, config=cfg)
    assert ip is None, "another machine on the same port is not the target"
    two = lambda h: {**cfg(h), "hostname": "10.0.0.12"}
    ip, _, _ = find_target("box", nets=[], sweep=lambda n, port: ["10.0.0.9", "10.0.0.12"], scan=lambda a, port: {key},
                           known=lambda k, port: {key}, config=two)
    assert ip == "10.0.0.12", "one machine on two addresses: the configured one"
    try:
        find_target("box", nets=[], sweep=lambda n, p: [], known=lambda k, p: set(), config=cfg)
        raise AssertionError("no pinned key: nothing to find by")
    except ValueError as e:
        assert "no host key pinned" in str(e)
    with tempfile.TemporaryDirectory() as d:
        old_env = os.environ.get("XDG_STATE_HOME"); os.environ["XDG_STATE_HOME"] = d
        try:
            assert ssh_opts("user@box") == list(SSH_OPTS.get("user@box", [])), (ssh_opts("user@box"), found_addresses(), found_path())
            write_found("user@box", {"address": "10.0.0.9", "keyname": "box", "found": 1})
            o = ssh_opts("user@box", check=False)
            assert o[-4:] == ["-o", "HostName=10.0.0.9", "-o", "HostKeyAlias=box"], o
            # found-address-fallback D1/D2: a silent found address gives way to a configured one with the same key
            f, gone = found_addresses()["user@box"], []
            down = lambda ep, t, w: {"ok": False, "detail": "ssh: No route to host"}
            vpn = lambda h: {"hostname": "100.64.0.7", "port": "22"}
            fb = lambda **kw: drop_stale_found("user@box", f, **{"tcp": down, "config": vpn, "known": lambda k, p: {key},
                                                                   "forget": lambda h, e: gone.append(h), "now": 1e9, **kw})
            _FOUND_CHECKED.clear()
            assert fb(scan=lambda a, p: {key}) is True and gone == ["user@box"], "same key: forgotten"
            assert fb(scan=lambda a, p: {key}) is False and len(gone) == 1, "checked once per FIND_EVERY"
            _FOUND_CHECKED.clear()
            assert fb(scan=lambda a, p: {other}) is False and len(gone) == 1, "another key there: kept"
            _FOUND_CHECKED.clear()
            assert fb(tcp=lambda ep, t, w: {"ok": True}, scan=lambda a, p: {key}) is False, "it answers: kept"
            _FOUND_CHECKED.clear()
            assert fb(config=lambda h: {"hostname": "10.0.0.9"}, scan=lambda a, p: {key}) is False, "same address"
            _FOUND_CHECKED.clear()
            assert fb(config=lambda h: {"hostname": "x", "proxyjump": "gw"}, scan=lambda a, p: {key}) is False, "proxy"
            assert "10.0.0.9" in found_note("user@box") and "find --forget" in found_note("user@box")
            st = PanelState("127.0.0.1", probe=False)
            saved = []
            got = st.find_moved("user@box", find=lambda h: ("10.0.0.12", "box", ["10.0.0.12"]),
                                save=lambda h, e: saved.append((h, e)), endpoint=lambda h: ("10.0.0.9", 22220))
            assert got == "10.0.0.12" and saved[0][1]["address"] == "10.0.0.12", saved
            assert st.find_moved("user@box", find=lambda h: ("10.0.0.9", "box", []), save=lambda h, e: saved.append(1),
                                 endpoint=lambda h: ("10.0.0.9", 22220)) is None and len(saved) == 1, "same address"
            assert os.path.dirname(found_path()) != lock_dir(), "not in the locks folder: the panel lists every JSON there"
            write_found("user@box", None)
            assert found_note("user@box") == ""
            assert ssh_opts("user@box") == list(SSH_OPTS.get("user@box", [])), (ssh_opts("user@box"), found_addresses(), found_path())
        finally:
            if old_env is None: os.environ.pop("XDG_STATE_HOME", None)
            else: os.environ["XDG_STATE_HOME"] = old_env
    # D4: a port that accepts and stays silent is not reachable; one that greets is
    for greeting, ok in ((b"", False), (b"SSH-2.0-test\r\n", True)):
        srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(1); port = srv.getsockname()[1]
        def serve(g=greeting):
            c, _ = srv.accept()
            if g:
                c.sendall(g)
            time.sleep(1.5); c.close()
        threading.Thread(target=serve, daemon=True).start()
        g = globals(); keep = g["ssh_endpoint"]; g["ssh_endpoint"] = lambda h: ("127.0.0.1", port)
        try:
            r = probe("user@box", timeout=0.5)
        finally:
            g["ssh_endpoint"] = keep; srv.close()
        assert r["ok"] is ok, (greeting, r)
        assert ok or "no SSH greeting" in r["detail"], r
        assert r["address"] == "127.0.0.1" and r["port"] == port and r["net"] == "loopback", r   # panel-address
    assert [net_kind(x) for x in ("192.0.2.10", "10.0.0.9", "100.64.0.5", "8.8.8.8", "127.0.0.1", "nope")] == \
        ["lan", "lan", "vpn", "public", "loopback", None]
    return 0


def main():
    if "--selftest" in sys.argv:
        return selftest()
    common = argparse.ArgumentParser(add_help=False)   # before or after the command, either works
    common.add_argument("--host", default=argparse.SUPPRESS, help="user@host, or local; default DESKTAPE_HOST")
    common.add_argument("--target", default=argparse.SUPPRESS,
                        help="a named target from the targets file; default DESKTAPE_TARGET")
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0], parents=[common])
    sub = ap.add_subparsers(dest="cmd", required=True)
    _add = sub.add_parser
    sub.add_parser = lambda *x, **k: _add(*x, parents=[common], **k)
    p = sub.add_parser("run"); p.add_argument("tape"); p.add_argument("--mode", default="test", choices=["test", "video"])
    p.add_argument("--repair", default="none", choices=["none", "model"],
                   help="model: a selector that matches nothing is repaired once by a small model, validated, and written "
                        "back (tolerant-replay); needs the Anthropic SDK and an API key")
    p.add_argument("--repair-model", default=REPAIR_MODEL, help=f"the repair model (default {REPAIR_MODEL})")
    p.add_argument("--var", action="append", metavar="NAME=VALUE", help="a tape variable; NAME=@file uploads the file")
    p.add_argument("--exclusive", action="store_true",
                   help="no other command of this session on the target while this one runs (exclusive-act)")
    queued = []          # fast-box-use D5: the commands that can wait in line
    queued.append(p)
    p = sub.add_parser("look"); p.add_argument("--window"); p.add_argument("--map"); queued.append(p)
    p.add_argument("--ocr", action="store_true"); p.add_argument("--full", action="store_true")
    p.add_argument("--text", action="store_true", help="add the window's text nodes")
    p.add_argument("--new", action="store_true", help="only lines that changed since the last look")
    p.add_argument("--grep", metavar="PATTERN", help="only lines matching this regex (case-insensitive)")
    p.add_argument("--all", action="store_true", help="ignore the map's ignore regions")
    p = sub.add_parser("act"); p.add_argument("step", nargs="+", help="one or more steps (act-several-steps)")
    queued.append(p)
    p.add_argument("--map"); p.add_argument("--window")
    p.add_argument("--new", action="store_true", help="then the window's lines that changed since the last look")
    p.add_argument("--append")
    p.add_argument("--var", action="append", metavar="NAME=VALUE", help="a tape variable; NAME=@file uploads the file")
    p.add_argument("--exclusive", action="store_true",
                   help="no other command of this session on the target while this one runs (exclusive-act)")
    p = sub.add_parser("wait", help="wait on the controller until an element appears or goes, or a window opens "
                                    "(fast-box-use)")
    p.add_argument("--for", dest="for_", metavar="SEL", help="a selector as `expect` takes it: YAML or @map.entry")
    p.add_argument("--gone", metavar="SEL", help="a selector as `absent` takes it")
    p.add_argument("--window", help="the window to read; alone: wait until a window with this title exists")
    p.add_argument("--map"); p.add_argument("--timeout", default="30m", help="at most 4h (default 30m)")
    p.add_argument("--every", default=str(WAIT_EVERY), help="seconds between polls (default 10, at least 2)")
    queued.append(p)
    p = sub.add_parser("grant", help="answer one macOS system prompt the target profile's grants: name (real-click-policy D3b)")
    p.add_argument("--button", required=True, help="the button to click, as the prompt shows it (e.g. Allow)")
    p.add_argument("--dry-run", action="store_true", help="find and check the prompt, click nothing"); queued.append(p)
    sub.add_parser("lock", help="who holds the target (box-lock)")
    sub.add_parser("unlock", help="give back this session's lock on the target now")
    sub.add_parser("targets", help="the named targets, with lock and status")
    p = sub.add_parser("book", help="book the target for this project for a time window (booking-and-panel)")
    p.add_argument("--for", dest="length", required=True, metavar="DURATION", help="45m, 2h, 1h30m (at most 4 h)")
    p.add_argument("--at", default="now", metavar="WHEN", help="now (default), +30m, 14:00 or 2026-11-08 14:00")
    p.add_argument("--note", help="what the booking is for, shown to the other projects")
    p.add_argument("--hold", action="store_true", help="nobody may use the target (e.g. it is switched off): refused "
                   "while someone uses it now; never yields or lapses as unused (booking-hold)")
    p = sub.add_parser("unbook", help="remove a booking of this project")
    p.add_argument("id", nargs="?", help="default: this project's only booking on the target")
    p.add_argument("--force", action="store_true", help="also another project's (a stale one)")
    p = sub.add_parser("handover", help="give this project's booking to another project, with no gap (booking-handover)")
    p.add_argument("id", nargs="?", help="default: this project's only booking on the target")
    p.add_argument("--to", required=True, metavar="PROJECT", help="the project that takes the booking over")
    p.add_argument("--force", action="store_true", help="also another project's booking (a person clearing up)")
    sub.add_parser("bookings", help="every target's bookings")
    p = sub.add_parser("find", help="find a target that moved on the local network, by its pinned SSH host key")
    p.add_argument("--save", action="store_true", help="connect to the found address from now on")
    p.add_argument("--forget", action="store_true", help="go back to the address in the ssh config")
    p = sub.add_parser("panel", help="a local web page: every target's lock, bookings, activity and live screen")
    p.add_argument("--port", type=int, default=PANEL_PORT)
    p.add_argument("--bind", default="127.0.0.1", help="the address to listen on (default 127.0.0.1: this machine only)")
    p = sub.add_parser("doctor", help="what this machine still needs, with the command that installs each")
    p.add_argument("--local", action="store_true", help="a Windows target on this machine")
    p.add_argument("--video", action="store_true", help="recording videos too")
    p = sub.add_parser("pair", help="pair this controller with a target: its own key, one restricted line (target-pairing)")
    p.add_argument("name", nargs="?")                         # --host (common) is the target's address here
    p.add_argument("--user"); p.add_argument("--os", choices=list(OSES)); p.add_argument("--label")
    p.add_argument("--from", dest="from_addr", metavar="IP,IP",
                   help="the addresses for from= (default: this machine's local-network and VPN IPv4)")
    p.add_argument("--no-vpn", action="store_true", help="leave VPN addresses (100.64.0.0/10) out of from=")
    p.add_argument("--check", action="store_true", help="key login, then the driver's window list")
    p.add_argument("--accept", metavar="LINE", help="on the target: add the controller's printed line (or @file holding it) for this user")
    p = sub.add_parser("unpair", help="take a paired target's line back, then the key and the profile")
    p.add_argument("name"); p.add_argument("--local-only", action="store_true", help="the target's line was removed by hand")
    p = sub.add_parser("knowledge", help="what desktape knows about the target's OS: the published base, then your own notes")
    p.add_argument("--os", dest="for_os", choices=list(OSES), help="this OS instead of the target's")
    p.add_argument("--where", action="store_true", help="only the paths, including where your own page goes")
    p = sub.add_parser("record", help="record the target's whole screen on its own, until Ctrl+C, a stop file or --seconds")
    p.add_argument("--seconds", type=float, help=f"stop after this many seconds (at most {RECORD_MAX:.0f})")
    p.add_argument("--until-file", metavar="PATH", help="stop when this file exists on the controller")
    p.add_argument("--name", help="the video's name (default: screen)")
    p.add_argument("--on-dead", choices=("fail", "alert"), default="fail",
                   help="a recording that stops growing: stop and exit 1 (fail, default), or only alert")
    p = sub.add_parser("chrome", help="a new Chrome window in an account's own profile, in front (chrome-profile)")
    p.add_argument("--account", metavar="EMAIL", help="the Google account whose profile to open")
    p.add_argument("--profile", metavar="DIR", help="the profile folder itself (Default, Profile 1, ...)")
    p.add_argument("--url", help="an http(s) address to open in the new window; percent-encoding is kept, & | < > ^ are refused on Windows")
    p.add_argument("--only", action="store_true", help="close the other Chrome windows (minimise them on a tidy: minimize target)")
    p.add_argument("--list", action="store_true", help="list the target's Chrome profiles and their accounts")
    queued.append(p)
    p = sub.add_parser("tidy", help="close every program with a window except the kept ones (scene-tidy)")
    p.add_argument("--keep", action="append", default=[], metavar="NAME", help="a program name or a window title's start")
    p.add_argument("--minimize", action="append", default=[], metavar="NAME", help="a program name or a window title's start to minimise")
    p.add_argument("--timeout", type=float, default=TIDY_WAIT, help="seconds each program has to close")
    queued.append(p)
    for q in queued:
        q.add_argument("--wait-queue", action="store_true",
                       help="when the target is held, wait in its line of waiters instead of stopping after 60 s; "
                            "DESKTAPE_QUEUE=1 sets it (fast-box-use)")
        q.add_argument("--queue-max", default="60m", help="how long to wait in line (default 60m)")
    p = sub.add_parser("status", help="the target's session: state, last step, last good step, strikes")
    p.add_argument("--json", action="store_true")
    # Old form kept: `desktape.py TAPE [--mode …]` means `run`.
    argv = sys.argv[1:]
    if argv and argv[0].endswith((".yaml", ".yml")):
        argv = ["run"] + argv
    a = ap.parse_args(argv)
    if getattr(a, "window", None):        # focus-window-id: a title, or a selector mapping
        a.window = window_arg(a.window)
    a.host, a.target = getattr(a, "host", None), getattr(a, "target", None)
    for stream in (sys.stdout, sys.stderr):
        if (stream.encoding or "").lower().replace("-", "") != "utf8":
            stream.reconfigure(encoding="utf-8", errors="replace")   # labels are UTF-8, whatever the console's code page
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        if a.cmd == "targets":
            return cmd_targets(a)
        if a.cmd == "bookings":
            return cmd_bookings(a)
        if a.cmd == "panel":                                     # booking-and-panel D5: every target, no choice
            return cmd_panel(a)
        if a.cmd == "doctor":
            return cmd_doctor(a)
        if a.cmd == "knowledge":                                 # os-knowledge: needs a target only to learn its OS
            return cmd_knowledge(a)
        if a.cmd in ("pair", "unpair"):                         # target-pairing: the name is the target
            return cmd_pair(a) if a.cmd == "pair" else cmd_unpair(a)
        a.host, a.target = choose_target(a.host, a.target)     # target-profiles
        if not a.host:
            ap.error("no target: pass --target NAME or --host user@host, set DESKTAPE_TARGET or DESKTAPE_HOST, "
                     f"or name a default in {targets_path()}")
        return {"run": cmd_run, "look": cmd_look, "act": cmd_act, "lock": cmd_lock, "unlock": cmd_unlock,
                "status": cmd_status, "tidy": cmd_tidy, "chrome": cmd_chrome, "grant": cmd_grant, "wait": cmd_wait, "record": cmd_record, "book": cmd_book,
                "unbook": cmd_unbook, "handover": cmd_handover, "find": cmd_find}[a.cmd](a)
    except TargetBusy as e:        # box-lock D3: another session drives this target
        print(f"desktape: {e}", file=sys.stderr)
        return 3
    except KeyError as e:          # a map name the map lacks: say which, no traceback
        print(f"desktape: {e.args[0]}", file=sys.stderr)
        return 2
    except (DeniedClick, ValueError, re.error) as e:   # a denied tape or a malformed map entry: before any tool call
        print(f"desktape: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
