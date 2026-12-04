# Design: win-hotkey-guard

## D1: Refuse at plan time, by the step's neighbour

desktape cannot tell from the driver whether a shell hotkey opened anything: the driver reports "Sent, effect not
verified". The plain `type` that follows goes to the foreground, which is whatever window is in front. The step
already has a form that fails closed: `into: <title>` sends nothing unless that window is in front. So the plan
check refuses the plain form right after a Win-key hotkey, before any tool call, and names the two safe forms
(`into:`, or a `focus` step in between). Win with only arrows and Shift arranges the window in front and keeps it
there, so it is exempt. The check sees one plan only: two separate `act` calls are not linked.

## D2: `look --window` parses a JSON dict

A `--window` value starting with `{` is read as YAML/JSON and handed to `focus` as its dict form, which already
matches by prefix or suffix and by program. The printed header and the `.look` state file use the title found.

## D3: A bare host is the site's root

Chrome shows `https://example.com/` as `example.com`, on Windows and on macOS (measured). Both sides are split into
scheme and rest. A rest with no `/`, `?` or `#` gets a `/`, so `example.com` matches `example.com/`. A look-alike
host (`example.com.evil.example`) still does not.
