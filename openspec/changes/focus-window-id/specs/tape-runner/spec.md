## ADDED Requirements

### Requirement: Focus one of several windows by its id
`focus` SHALL accept `window_id`, alone or with `title` (exact, `prefix` or `suffix`), and focus exactly that window;
with a title, the window's title SHALL fit it as well. A `window_id` that matches no window, or a window whose title
does not fit, SHALL fail the focus with an error naming the id and, when the window exists, its real title. When
several windows fit a title and no `window_id` is given, the first SHALL be focused as before, a warning SHALL name
the other windows' ids, and `look` SHALL print the id and pid of the window it read and the ids of the others.

#### Scenario: three Chrome profiles with one title
- **WHEN** three windows are titled `AI+ CRM - Google Chrome` and a step focuses `{title: "AI+ CRM - Google Chrome", window_id: 30}`
- **THEN** the window with id 30 is focused, whichever comes first in the window list

#### Scenario: the window is gone
- **WHEN** a step focuses `{window_id: 30}` and no window has that id
- **THEN** the focus fails with an error naming window 30

#### Scenario: the id and the title disagree
- **WHEN** a step focuses `{title: "Notes", window_id: 30}` and window 30 is titled `Inbox`
- **THEN** the focus fails naming the real title `Inbox`

#### Scenario: look names the others
- **WHEN** `look --window "AI+ CRM - Google Chrome"` runs and three windows have that title
- **THEN** its header names the window read (`window <id>, pid <pid>`) and lists the other two ids

### Requirement: A window selector on the command line
`--window` of `look`, `act` and `wait` SHALL take either a title or a YAML flow mapping with the keys `focus` takes
(`title`, `prefix`, `suffix`, `app`, `window_id`). `look` SHALL accept a map whose `window:` is such a mapping.

#### Scenario: a suffix from the command line
- **WHEN** `look --window '{title: " - Google Chrome", suffix: true}'` runs
- **THEN** the front Chrome window is read, whatever its tab's title

#### Scenario: a dict window in the map
- **WHEN** `look --map m.yaml` runs and the map's `window:` is `{title: " - Google Chrome", suffix: true}`
- **THEN** look reads that window and does not crash

### Requirement: Unlock frees the project's own stale lease in one call
When the lock being given back carries a lease taken over from a session of the same label, `unlock` SHALL remove the
lock instead of handing it back to that lease. A lease taken from another label SHALL still be handed back.

#### Scenario: the project's own earlier lease
- **WHEN** a session of label `proj-a` took over a dead lease of label `proj-a` and runs `unlock`
- **THEN** the target is free after that one call

#### Scenario: another project's lease
- **WHEN** the panel took over a dead lease of label `proj-a` and runs `unlock`
- **THEN** the lease goes back to `proj-a`, as before
