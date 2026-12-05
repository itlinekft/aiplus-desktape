# Design — chrome-profile

## Decisions

### D1. The account decides the profile, in a fixed order
1. `--profile DIR`, as given.
2. The target's `chrome_profiles:` map in the targets file (private: it names accounts, so it never goes in the
   repository). This is the deterministic answer, and the only one for a profile two lookups cannot tell apart.
3. `Local State` → `profile.info_cache[dir].user_name` equal to the account (case ignored): Chrome's own sign-in.
4. `<dir>/Preferences` → `account_info[].email`: an account signed in on the web inside that profile.

A step with exactly one profile wins. Two or more at the same step, or none at all, stop the command before
anything starts, with each profile's folder, name and accounts printed, and the `chrome_profiles:` line to add.

### D2. Started in the desktop session, as a person would
Windows: a one-off scheduled task in the desktop session (`/it`, the same form as the recorder's) runs
`cmd /c start "" chrome --profile-directory="DIR" --new-window [URL]`; a running Chrome hands it to its own process.
macOS: `open -na "Google Chrome" --args --profile-directory=DIR --new-window [URL]` over SSH. The folder name is
checked against `[A-Za-z0-9 _.-]+` first, so it cannot break out of either command line. The URL must be `http(s)`.

### D3. The new window is found by a diff, not by its title
A window title does not carry the profile (measured on Windows). desktape lists Chrome's windows before and after
the start, waits up to 15 s for a new one, and takes the new window with the largest area (a translate bubble is a
window of its own, measured). It is brought to the front through `bring_to_front`, so it is the last active Chrome
window: the one Claude Desktop's sign-in and any other program's link open in (reported by the owner, 2026-12-05).

### D4. `--only` uses tidy's own way of closing
Every Chrome window that existed before is closed with Alt+F4 (Windows) or Cmd+Shift+W (macOS), each brought to the
front first and checked gone; on a `tidy: minimize` target it is minimised instead (tidy-minimize-only D2). Then
the new window is brought to the front again.

### D5. No new driver tool
Listing, bringing to the front and keys are tools already on `ALLOWED`; the start goes over SSH like the recorder.
The command takes the target's lock like `tidy`.
