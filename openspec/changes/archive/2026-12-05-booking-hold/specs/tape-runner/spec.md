## ADDED Requirements

### Requirement: A held booking keeps a target that nobody uses
`book --hold` SHALL make a booking that keeps every other project's commands out for its whole window, never
yields after the idle time and is never removed as unused. When it starts now, it SHALL be refused with exit code 1
while another session holds the target (a running command or a live lease). `bookings` SHALL show it as `hold`.

#### Scenario: the target is free
- **WHEN** `DESKTAPE_LABEL=heavy-run desktape.py book --target vm --for 2h --hold` runs and nobody holds the target
- **THEN** it exits 0, and another project's `look` on it stops with exit code 3 naming the booking

#### Scenario: the target is in use
- **WHEN** the same command runs while another session holds its lease
- **THEN** it exits 1 with "it is in use now" and no booking is made

#### Scenario: an unused hold
- **WHEN** a hold has not been used for longer than the idle and no-show times
- **THEN** another project's command is still refused, and the booking stays until it ends or is removed
