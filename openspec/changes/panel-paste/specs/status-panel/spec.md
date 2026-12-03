## ADDED Requirements

### Requirement: The person's clipboard pastes onto the target

While control is on in the zoomed view, Ctrl+V or Cmd+V without Shift or Alt SHALL type the text on the person's own
clipboard on the target, as typed text: redacted in the audit and never shown on the page beyond its length. When the
person's clipboard holds no text, the key combination SHALL go to the target as before. A text longer than 5000
characters SHALL NOT be typed, and the page SHALL say why.

#### Scenario: pasting a password from the person's clipboard

- **WHEN** control is on for a target, a password field there has the focus, and the person presses Ctrl+V with a password on their own clipboard
- **THEN** the password is typed into the field, the audit holds `<redacted>` for it, and the page shows only the number of characters

#### Scenario: nothing to paste on the person's side

- **WHEN** control is on and the person presses Ctrl+V while their clipboard holds no text
- **THEN** Ctrl+V goes to the target, which pastes its own clipboard
