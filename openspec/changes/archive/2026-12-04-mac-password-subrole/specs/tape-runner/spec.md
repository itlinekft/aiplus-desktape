## MODIFIED Requirements

### Requirement: A selector can require a password field
`look` SHALL mark an element the driver reports with `is_password: true`, or on macOS with the subrole
`AXSecureTextField`, and a `click`, `expect` or `set` selector with `password: true` SHALL fail without sending its
action unless the matched element is reported as a password field in one of these two ways; an element with neither
report SHALL count as not a password field.

#### Scenario: A secret into a password field
- **WHEN** a step is `set: {label: Jelszó, role: Edit, env: PW, secret: true, password: true}` and the Edit is reported with `is_password: true`
- **THEN** the value is set

#### Scenario: A password field on a Mac
- **WHEN** the same step matches an Edit that the macOS driver reports with `subrole: AXSecureTextField` and no `is_password`
- **THEN** the value is set, and `look` shows the Edit with `password=yes`

#### Scenario: A plain field
- **WHEN** the same step matches an Edit with neither `is_password: true` nor that subrole
- **THEN** the step fails with "not reported as a password field", and no value is set
