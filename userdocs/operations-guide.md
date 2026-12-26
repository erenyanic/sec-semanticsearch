# Operations guide

## Accounts and offboarding

## Rate limits

Each account has its own limits, counted per minute, on whatever computer and browser it is used. Administrators have the same ones, and so has each [token](#tokens-for-machine-callers).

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

A program that calls the API uses a token instead of an account. A token has one permission and opens only what that permission names. It cannot sign in to the application.

Administrators manage tokens under **Tokens**. The page lists the permissions this version has; while there are none, no token can be created.

### Create a token

1. Enter a name that says which program uses it. Give each program a token of its own, so you can revoke one without stopping the others.
2. Choose the permission, and after how long the token expires.
3. Copy the token. It is shown only once; the application stores only a hash of it.

Save the token in a file that only the program can read, never in a command, a script or an environment variable. The program sends it in the `Authorization` header, as `Bearer` and the token. With `curl`, keep the whole header in the file:

```bash
install -m 600 /dev/null token-header   # an empty file that only you can read
nano token-header                       # Authorization: Bearer sec_search_...
curl -H @token-header https://<your address>/<the route>
```

### Replace or revoke a token

A token cannot be changed or shown again. To replace one, create a second token under another name, give it to the program, then revoke the first. Revoking works at once and cannot be undone. Revoked tokens stay in the list.

**Last used** is accurate to a minute. A token that is never used can probably be revoked.

A token belongs to the installation, not to the administrator who created it. It goes on working when that account is disabled or deleted, so when an administrator leaves, replace the tokens they created: they may have kept a copy.

### Refused tokens

| Answer | Meaning |
| --- | --- |
| `401 invalid_token` | The token is unknown, has expired or was revoked |
| `401 not_signed_in` | The request has no token, or what it sent is not one of this application's |
| `403 token_permission_refused` | The token is valid, but its permission does not cover the request |
| `429 rate_limited` | The token reached its limit; `Retry-After` says how many seconds to wait |

The API's log shows `token_created`, `token_revoked`, `token_refused` and `token_permission_refused` in lines with `SECURITY_AUDIT`, with the token's number where it is known, never the token.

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
