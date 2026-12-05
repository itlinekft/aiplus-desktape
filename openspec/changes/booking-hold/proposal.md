# Proposal: booking-hold

## Why

A heavy test run will use the Linux host of a Windows VM target, and the owner wants that VM shut down for the
run's duration, but only when nobody has the target booked or is using it. An ordinary booking cannot keep the
target for such a run: nobody uses a switched-off machine, so the booking yields to others after 5 minutes and is
removed as a no-show after 10. Checking first and booking afterwards would leave a gap in which another project
could take the machine.

## What changes

- `book --hold` makes a booking that never yields and is never removed as unused, and that keeps every other
  project's commands out until it ends or is removed.
- A hold that starts now is refused while another session holds the target (a running command or a live lease).
  So "book with `--hold`" is the single atomic check: exit code 0 means the target was free and is now held, and
  1 means it is not, with the reason on stderr.
- `bookings` and the booking's description show `hold`.

## Impact

`desktape.py` (`BoxLock.book`, `blocker`, `_touch_bookings`, `describe_booking`, the `book` parser), the selftest,
`docs/user-guide.md`, `README.md`, `skills/desktape/SKILL.md`, the CHANGELOG.
