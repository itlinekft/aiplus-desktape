# Tasks: chrome-url-percent

- [x] 1.1 `chrome_start_cmd`: macOS any non-whitespace http(s) address; Windows `%XX` only, and refuse a `%NAME%` that is defined on the target (names from `set`); clearer refusal text; selftest [REQ: a-percent-encoded-address-opens-in-chrome]
- [x] 1.2 Measure on the Windows 11 test VM: `chrome --url` with `%3A` opens the address unchanged; a `%OS%` address is refused [REQ: a-percent-encoded-address-opens-in-chrome]
- [x] 1.3 `docs/MEASURED.md`, CHANGELOG [REQ: a-percent-encoded-address-opens-in-chrome]
