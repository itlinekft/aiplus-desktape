## ADDED Requirements

### Requirement: Chrome opens in the account's own profile
`desktape.py chrome --account EMAIL` SHALL open a new Chrome window on the target in the profile of that account and
bring it to the front. The profile SHALL be taken from `--profile`, else the target's `chrome_profiles:` map, else
the single profile whose Chrome sign-in is the account, else the single profile whose web sign-ins include it. When
none or more than one profile qualifies at the deciding step, the command SHALL start nothing, exit non-zero and list
the profiles with their accounts.

#### Scenario: a mapped account
- **WHEN** the target's `chrome_profiles:` maps the account to `Test Profile` and `chrome --account` runs
- **THEN** Chrome is started with `--profile-directory="Test Profile" --new-window` and the new window is in front

#### Scenario: an account signed in to two profiles
- **WHEN** no map names the account and two profiles' Chrome sign-in is that account
- **THEN** nothing is started and both folders are printed with the `chrome_profiles:` line to add

#### Scenario: a folder name that could break the command line
- **WHEN** `--profile 'a" & calc'` is given
- **THEN** the command is refused before anything is sent

### Requirement: Only the account's window stays
`chrome --only` SHALL close every Chrome window that existed before the start, or minimise it on a target whose
profile says `tidy: minimize`, and SHALL then bring the new window to the front.

#### Scenario: a person's machine
- **WHEN** `chrome --account … --only` runs on a `tidy: minimize` target with two other Chrome windows
- **THEN** both are minimised, none is closed, and the new window is in front

### Requirement: The target's Chrome profiles are listed
`desktape.py chrome --list` SHALL print each Chrome profile of the target with its folder, its name, its Chrome
sign-in, its web sign-ins and the accounts the targets file maps to it.

#### Scenario: a profile signed in only on the web
- **WHEN** a profile's `Local State` entry has no `user_name` and its `Preferences` list one account
- **THEN** the line shows no Chrome sign-in and that account as a web sign-in
