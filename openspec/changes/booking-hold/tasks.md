# Tasks: booking-hold

- [x] 1.1 `BoxLock.book(hold=True)`: refused while another session holds the target; `hold` on the booking; never yields or lapses (`blocker`, `_touch_bookings`); `book --hold`; selftest [REQ: a-held-booking-keeps-a-target-that-nobody-uses]
- [x] 1.2 Measure on the controller with box2: a hold refused while a lease is live, made when free, another project's `look` stopped with exit 3, `unbook` frees it [REQ: a-held-booking-keeps-a-target-that-nobody-uses]
- [x] 1.3 `docs/user-guide.md`, `README.md`, `skills/desktape/SKILL.md`, CHANGELOG [REQ: a-held-booking-keeps-a-target-that-nobody-uses]
