## ADDED Requirements

### Requirement: A percent-encoded address opens in Chrome
`chrome --url` SHALL accept a percent-encoded http(s) address. On macOS it SHALL accept any http(s) address without
whitespace. On Windows it SHALL accept `%` only before two hex digits, and SHALL refuse the address, starting
nothing and naming the variable, when the text between two `%` signs names an environment variable defined on the
target; `& | < > ^`, quotes and whitespace SHALL stay refused there.

#### Scenario: a search address on Windows
- **WHEN** `chrome --account … --url "https://www.google.com/search?q=desktape%3Atest"` runs on a Windows target
- **THEN** the new window opens that address with `%3A` unchanged

#### Scenario: a defined variable between two signs
- **WHEN** the address on a Windows target is `https://a.example/%DEBUG%20` and the target defines `DEBUG`
- **THEN** nothing is started and the refusal names `DEBUG`

#### Scenario: an ampersand on macOS
- **WHEN** the address on a macOS target is `https://a.example/?x=1&y=2`
- **THEN** it is passed single-quoted to `open` and accepted
