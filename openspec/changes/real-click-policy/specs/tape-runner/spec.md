## ADDED Requirements

### Requirement: A real click on macOS is aimed at one window

On a macOS target an `os: true` click step SHALL post a real click through desktape's input helper, and SHALL click
only when the system's window list puts the step's window topmost at the point. A point on another window SHALL fail
the step without a click, naming that window's owner.

#### Scenario: the point is covered

- **WHEN** an `os: true` click on a Mac aims at Claude Desktop and another app's window covers the point
- **THEN** nothing is clicked and the failure names the covering app

### Requirement: The target profile decides real input

A target profile SHALL accept `use: test | personal`; without it a profile with `tidy: minimize` SHALL be
`personal` and any other `test`. A real click SHALL need the target's lock, and on a `personal` target also an
active booking of the session's own label. The driver's own refusal SHALL NOT decide an `os: true` click on macOS.

#### Scenario: a personal machine with a booking

- **WHEN** a real click step runs on a `personal` target and the session has no active booking there
- **THEN** nothing is clicked and the failure says to book the machine first

### Requirement: A click on a system prompt needs a devauth authorization

Until a devauth grant binding is decided, a real click whose point lands on a system prompt (a window not on the
ordinary layer, or owned by a system prompt agent), or a step aimed at such a window itself, SHALL fail without a
click, saying it needs a person (panel click) or a grant listed in the target profile. Once decided, such a click SHALL
be sent only with a one-time authorization on standard
input, signed by devauth's key and verified with OpenSSH signature verification against the configured signers
file, naming that target, the prompt's owner, a text the prompt shows and the button. An expired, reused, unsigned
or mismatching authorization SHALL fail the step without a click. A person's click from the panel SHALL need none.

#### Scenario: an agent clicks Allow without an authorization

- **WHEN** an agent's `act` step clicks "Allow" on a macOS consent prompt with no authorization
- **THEN** nothing is clicked and the failure says the prompt needs a person (panel click)

#### Scenario: devauth authorizes the click

- **WHEN** devauth runs the step with a signed authorization for this target, this prompt and "Allow"
- **THEN** the click is sent, the audit names the authorization's nonce, and the same authorization is refused the next time

### Requirement: A grant listed in the target profile answers the prompt it names

A target profile SHALL accept `grants:`, each entry naming a prompt owner, a text of at least 12 characters the
prompt shows, a button and the owner's recorded decision; an entry missing one, or whose text names a program the
agent runs through, SHALL make the profile invalid. `desktape.py grant --button <label>` SHALL click only a system
prompt whose owner and shown text match an entry with that button, through a real click at the button's OCR'd
point, only on a `use: test` target (a `personal` target's prompts stay a person's), and SHALL fail when the
prompt is still there after the click. A prompt whose text names a program the agent runs through SHALL be refused without a click. The audit
SHALL record the owner, button, decision and point, and SHALL NOT record the prompt's text. `--dry-run` SHALL check
everything and click nothing.

#### Scenario: the listed microphone prompt

- **WHEN** a Mac's profile lists `{owner: UserNotificationCenter, text: "would like to access the microphone",
  button: Allow, decision: …}` and that prompt is on screen for the engine under test
- **THEN** `grant --button Allow` clicks Allow once, the prompt goes, and the audit names the decision

#### Scenario: a personal machine

- **WHEN** the same grant is listed on a target with `use: personal`
- **THEN** nothing is clicked and the failure says the prompt stays a person's

#### Scenario: a prompt nobody listed

- **WHEN** a prompt asks for the contacts, or names Terminal, and only the microphone grant is listed
- **THEN** nothing is clicked and the failure says no grant matches, or that the agent's own reach is a person's act
