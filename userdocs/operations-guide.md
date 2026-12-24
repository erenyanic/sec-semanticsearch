# Operations guide

## Accounts and offboarding

## Rate limits

Each account has its own limits, counted per minute, on whatever computer and browser it is used. Administrators have the same ones.

| Setting | Limits | Default |
| --- | --- | --- |
| `API_RATE_LIMIT_SEARCH` | Searches | 60 |
| `API_RATE_LIMIT_INGEST` | Ingest requests | 10 |
| `API_RATE_LIMIT_DELETE` | Deletes, cancelling an ingest and unloading the model | 30 |
| `API_RATE_LIMIT_GENERAL` | Everything else | 120 |

`0` switches a limit off. A change takes effect when the API restarts. Whoever reaches a limit sees how many seconds to wait. Before sign-in the general limit applies to the network address instead. The health check has no limit.

### Failed sign-ins

After 10 wrong passwords in 15 minutes a username is locked, even for the right password, until enough of that time has passed, about 17 minutes at most. Someone who keeps guessing can lock it again. A wrong current password on the account page counts too. Users who are signed in stay signed in. These limits cannot be changed.

To let someone back in at once, send them a new password link under **Users**; the lock ends when they set the new password. They should sign in right away: once signed in, they are not affected by further guesses. If the only administrator is locked out, print a link on the server ([install guide](install-guide.md)).

A second limit, 100 wrong passwords in 15 minutes, applies to each network address.

The API's log shows each attempt in a line with `SECURITY_AUDIT`: `sign_in_failed` with the account's number, or `account=unknown`, and `sign_in_limit_reached`. What was typed is never logged. The number after `request=` is also in the answer's `X-Request-ID` header.

### What resets the counts

The counts are in the database, so restarting the application does not reset them. If the database itself crashes, they start again from zero, which also ends any lock. Backups do not contain them.

## Tokens for machine callers

## Settings and the settings ledger

## Notices

## Keys and the key kit

## Certificates

## The ingest queue

### The EDGAR pause

### Maintenance

## Retention

## Re-embedding

## Calibration

## Backup and restore

### Recovery objectives

## Upgrades

### The support policy

### What a failed upgrade does

## Failure modes
