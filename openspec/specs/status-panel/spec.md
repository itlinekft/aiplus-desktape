# status-panel Specification

## Purpose
TBD - created by archiving change booking-and-panel. Update Purpose after archive.

## Requirements

### Requirement: A local status panel shows every target

`desktape.py panel` SHALL serve a web page on the controller, bound to 127.0.0.1 unless another address is given,
that shows for every named target, and every target with a lock or booking file: whether its SSH endpoint answers,
who holds it and with which command, until when, its session state, its bookings and its recent activity. The page
SHALL refresh itself, SHALL offer no way to change anything, and SHALL refuse requests whose `Host` header names
another host.

#### Scenario: a target in use

- **WHEN** project P runs a tape on a target and the panel is open
- **THEN** within a few seconds the target shows P, the command, that it is running, and its session state

#### Scenario: a booked target

- **WHEN** a target has a booking for later today
- **THEN** the panel lists it with its project, start, end and note

### Requirement: The panel shows every target's screen live

The panel SHALL offer a grid view of the targets' whole screens, refreshed at a rate set in the page (default one
frame per second), with the number of columns, the targets shown and the image size set in the page, a full-screen
mode, and a single-target view. Frames SHALL come from the driver's read-only `get_desktop_state` under the panel's
own session label, SHALL be requested only while the view is open, SHALL NOT take the target's lock, and SHALL NOT
start a missing driver daemon. Each tile SHALL show the target's name, its holder or booking and the frame's age,
and SHALL mark a frame that is out of date.

#### Scenario: watching two targets

- **WHEN** the grid is open with two targets at one frame per second
- **THEN** each tile shows that target's current screen, a newer frame about every second, and its holder

#### Scenario: nobody watches

- **WHEN** the grid has been closed for more than 10 seconds
- **THEN** the panel holds no driver connection to any target

#### Scenario: a target that does not answer

- **WHEN** a target's driver cannot be reached
- **THEN** its tile shows the error and the age of its last frame, and the other tiles go on

### Requirement: The live grid fits the window

The grid view SHALL size its tiles to the visible area at the frames' aspect ratio, so that every shown target is
visible without scrolling, in a window and in full screen, and SHALL recompute the size when the window changes.
With the column setting on automatic, it SHALL choose the column count that gives the largest tiles.

#### Scenario: three targets in a window

- **WHEN** the grid shows three targets in a 1600×1000 window
- **THEN** all three tiles are fully visible and the page does not scroll

### Requirement: A person controls a target from the panel

A click on a tile SHALL show that target alone, full screen, at a higher frame rate set in the page. In that view,
the first click or key press SHALL take control, and while control is on, a click, right click, wheel turn or key
press on the frame SHALL be sent to that target's screen at the matching point, through the driver, with no remote
desktop. Viewing alone SHALL NOT take the target. Taking control SHALL take the target's lock as the panel's own
session and SHALL be refused, naming the holder, while another session holds the target or another project's
booking is active. Leaving the view, two minutes without input, or stopping the panel SHALL give the lock back. Control SHALL
be possible only when the panel listens on this machine, and only with the token of the page the panel served.
Typed text SHALL be redacted in the audit.

While a target is blocked — another project's booking is active or a live run holds it — the page SHALL offer an
override control start, behind a confirm that names the blocker. Overriding control SHALL send the person's clicks,
right clicks, wheel turns, drags and keys to the machine without taking the lock: the booking and the run stay
untouched, the panel renews nothing and unlocks nothing, and the mode never turns itself into ordinary exclusive
control. Overriding control SHALL be visible as such on the tile and in the zoomed bar, and the start SHALL be
recorded in the activity with the block kind. Overriding control SHALL be offered under the same gates as ordinary
control (this machine, the page's token).

#### Scenario: clicking a button on the frame

- **WHEN** control is on for a target and the person clicks a button seen on the frame
- **THEN** the driver clicks the same point of the target's screen, and the next frame shows the result

#### Scenario: an agent holds the target

- **WHEN** an agent's session holds the target and the person clicks on its zoomed frame
- **THEN** nothing is sent to the start of a normal control, the refusal names the agent's project and command, and the page offers the override button

#### Scenario: an agent while the person controls

- **WHEN** control is on and an agent calls `look` on that target
- **THEN** the agent waits and stops with exit code 3, naming the panel as the holder

#### Scenario: a request without the token

- **WHEN** a request to a control endpoint lacks the page's token, or comes with a foreign Origin
- **THEN** it is refused with 403 and nothing is sent to the driver

#### Scenario: stepping in during a booking

- **WHEN** another project's booking is active, the person confirms the override in the zoomed view and clicks a button on the frame
- **THEN** the click reaches the machine, the booking stays until its end, and the panel holds no lock on the target

#### Scenario: a UAC prompt during an automated run

- **WHEN** an automated run holds the target and a UAC prompt needs a person, the person overrides and clicks the prompt's button
- **THEN** the click reaches the machine, the run's lock is untouched, and the run's next step sees the prompt answered

#### Scenario: the override ends quietly

- **WHEN** overriding control is on and the person leaves the zoomed view, or two minutes pass without input
- **THEN** control ends, nothing is unlocked, the run and the booking go on, and the tile badge is back to the blocked target's own

#### Scenario: the blocker clears mid-session

- **WHEN** overriding control is on and the booking ends while the person keeps working
- **THEN** the person's clicks keep reaching the machine, no lock is taken, and the control stays override until it ends

### Requirement: The zoomed view keeps its controls off the target's screen

In the zoomed view the panel's own controls SHALL lie outside the frame, and SHALL offer the keys a browser does
not pass to a page. In full screen the page SHALL lock the keyboard where the browser supports it, so Escape and
browser shortcuts reach the target. A click SHALL leave a mark at its point until the next frame; a double click
SHALL reach the target as one double click; a press, move and release on the frame SHALL reach it as one drag.

#### Scenario: the window's close button

- **WHEN** the zoomed frame shows a window maximised on the target and the person clicks its close button
- **THEN** the click reaches the target, not a control of the panel

#### Scenario: a drag

- **WHEN** control is on and the person drags across text on the frame
- **THEN** the target receives one drag from the press point to the release point

### Requirement: A person takes over a lease

When a target is held only by another session's lease, with no running command and no active booking of another
project, the zoomed view SHALL offer to take it over. Taking over SHALL take the lock for the panel, and giving the
lock back SHALL restore the replaced session's lock with a fresh lease and its session state. A running command and
another project's booking SHALL NOT be taken over.

#### Scenario: an agent between steps

- **WHEN** an agent's lease holds the target, the person takes it over, works, then leaves the zoomed view
- **THEN** the agent's lock is back with a fresh lease and its session state, and its next command runs

#### Scenario: a running command

- **WHEN** an agent's command is running on the target
- **THEN** take over is not offered and a control request is refused naming the agent, with the override offered instead

### Requirement: The status page reads at a glance

The status cards SHALL fill the page width; badges SHALL stay readable in dark mode; long steps SHALL be shortened
with the full text on hover; consecutive commands of one project SHALL be folded into one line; each target SHALL
show its bookings and current hold on a 24-hour strip. A refusal SHALL be worded in the page's language. A grid
tile whose session is stuck, blocked or failed SHALL be marked in red and counted in the page title.

#### Scenario: a busy agent

- **WHEN** one project ran 12 commands in a row on a target
- **THEN** the card shows one line for them with the count and the time span

### Requirement: The panel's audit stays small

Successful frame calls SHALL be summarised in the audit once a minute per tool; failed calls SHALL be written one
by one.

#### Scenario: an hour of three live screens

- **WHEN** three targets are watched at 1 frame per second for a minute
- **THEN** the audit gains about one line per target for that minute, not 180

### Requirement: The panel finds a target that moved

When a target with a pinned host key does not answer, the panel SHALL look for it by that key at most every
10 minutes, SHALL use the address it finds and log the move. A target counts as reachable only when its SSH server
sends its greeting.

#### Scenario: an address changed while the panel ran

- **WHEN** a watched target restarts on another address of the local network
- **THEN** the panel shows its screen again within about 10 minutes, without anyone editing a file

#### Scenario: a port that accepts and stays silent

- **WHEN** a host's port forward accepts the connection and the machine behind it sends nothing
- **THEN** the panel shows the target as not reachable, naming the missing SSH greeting

### Requirement: The live screens send only what changed

A Windows target's live screen SHALL be the H.264 stream in the grid as well as in the zoomed view, whenever the
target has ffmpeg, so that an unchanged screen costs almost no network. Where the panel takes driver frames, it SHALL
take them less often while the screen does not change, at most 3 s apart, and at the asked rate again after a
change or an input.

#### Scenario: an idle Windows screen in the grid

- **WHEN** the grid shows a Windows target at 1 frame a second and nothing changes on its screen
- **THEN** the panel's connection to it carries a few kilobytes a second, not a whole image every second

#### Scenario: the pointer in the zoomed view

- **WHEN** control is on for a Windows target zoomed at 10 frames a second and the pointer moves
- **THEN** the moved pointer shows in the panel's frame within about a third of a second

#### Scenario: an idle Mac screen

- **WHEN** the grid shows a macOS target whose screen does not change
- **THEN** the driver frames come at most 3 s apart instead of every second, and at the asked rate again after the
  screen changes

### Requirement: The panel shows the address each target is reached on
The panel's reach probe SHALL report the IP address and port it connected to for each target and the kind of network
(local network, VPN, loopback or public); a target's tile in the live grid and its status card SHALL show the
address with that kind, and the port only when it is not 22.

#### Scenario: A target reached over a VPN
- **WHEN** a target's SSH destination resolves to an address in `100.64.0.0/10`
- **THEN** its tile header shows that address followed by "VPN"

#### Scenario: A target behind a port forward on the local network
- **WHEN** a target's SSH destination is a private address with port 2222
- **THEN** its tile header shows `<address>:2222 · LAN`

### Requirement: A click the driver refuses on a Mac reaches a system prompt

When control is on for a macOS target and the driver refuses a click because the point is over an app that is not
in front, the panel SHALL send the same click, at the same point, through desktape's own input helper on that Mac as
a real mouse click, and SHALL record it in the input audit. Any other refusal SHALL be shown on the page as before. A
click the driver accepts SHALL still go through the driver, and tapes and `act` SHALL NOT use this path.

#### Scenario: a consent prompt over another app

- **WHEN** control is on for a macOS target, a system consent prompt sits over Claude Desktop, and the person clicks the prompt's button on the frame
- **THEN** the driver refuses the click as not in front, the panel sends the click through the input helper at that point, and no error is shown on the page

#### Scenario: another driver error

- **WHEN** the driver refuses a panel click on a macOS target for another reason
- **THEN** the page shows the driver's error and the helper sends nothing
