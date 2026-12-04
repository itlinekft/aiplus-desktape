## ADDED Requirements

### Requirement: Input right after a Win-key hotkey names its window
A `type` or `key` step that directly follows a `hotkey` step containing the Win key SHALL be refused before any tool
call unless it carries `into:` or a `focus` step comes between them; a Win-key hotkey made only of arrows and Shift
SHALL be exempt.

#### Scenario: Win+R then plain typing
- **WHEN** an `act` is `{hotkey: [win, r]}` then `{type: notepad}`
- **THEN** it is refused with "right after a Win-key hotkey" and nothing is sent

#### Scenario: Win+R then typing into the dialog
- **WHEN** the second step is `{type: {text: notepad, into: Futtatás}}`
- **THEN** the plan is accepted, and the text is sent only if `Futtatás` is in front

#### Scenario: arranging a window
- **WHEN** the steps are `{hotkey: [win, down]}` then `{type: x}`
- **THEN** the plan is accepted

### Requirement: look by the focus forms
`look --window` SHALL accept a JSON object with the `focus` step's keys (`title`, `prefix`, `suffix`, `app`) and read
the window that `focus` would pick, printing the title found.

#### Scenario: a browser window by its suffix
- **WHEN** `look --window '{"title": " - Google Chrome", "suffix": true, "app": "chrome"}'` runs and a Chrome window is open
- **THEN** that window is read and its full title is printed

## MODIFIED Requirements

### Requirement: A step can require the page's address before the next step
A `check_value: {role, prefix}` step SHALL pass only when the focused window's shallowest element of that role is
the only one at its depth and its value, as the driver reports it, starts with `prefix`. A
`check_value: {address_bar: true, prefix}` step SHALL pass only when exactly one `Edit` of the focused window lies
outside every `WebArea` and `Document`, and its value starts with `prefix`. When that value shows no scheme, both
sides SHALL be compared without the scheme, and a bare host SHALL count as the host followed by `/`; such a prefix
SHALL name its host and the `/` after it, and the step SHALL be refused before any tool call otherwise. In every
other case the step SHALL send nothing, fail with a sentence ending "so the steps after it were not run", and the
steps after it SHALL not run.

#### Scenario: the right page with a foreign frame
- **WHEN** the top Document's value starts with the prefix and a frame's Document has another address
- **THEN** the step passes

#### Scenario: the address only in the query
- **WHEN** the top Document's value is `https://evil.example/?u=<prefix>`
- **THEN** the step fails with "does not start with" and the following `set` is not run

#### Scenario: two pages at the top
- **WHEN** two Document elements share the shallowest depth
- **THEN** the step fails naming both

#### Scenario: a Mac address bar without the scheme
- **WHEN** the step is `check_value: {address_bar: true, prefix: "https://accounts.example/signin/pwd?"}` and the bar outside the WebArea shows `accounts.example/signin/pwd?hl=hu`
- **THEN** the step passes, logged as compared without the scheme

#### Scenario: a page that draws its own address bar
- **WHEN** the page holds a toolbar with an Edit labelled like the bar whose value starts with the prefix, and the real bar shows another address
- **THEN** the step fails with "does not start with"

#### Scenario: a host that only starts the same way
- **WHEN** the bar shows `accounts.example.evil.example/signin/pwd?`
- **THEN** the step fails with "does not start with"

#### Scenario: a prefix without the end of its host
- **WHEN** the step is `check_value: {address_bar: true, prefix: "https://accounts.example"}`
- **THEN** it is refused before any tool call, naming the `/` after the host

#### Scenario: a site's root
- **WHEN** the bar shows `example.com` and the prefix is `https://example.com/`
- **THEN** the step passes
