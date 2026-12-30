# Operations guide

## Accounts and offboarding

When someone leaves, disable their account under **Users**. Delete it only when you also have to erase their personal data.

| | Disable | Delete |
| --- | --- | --- |
| Signed out everywhere, cannot sign in | At once | At once |
| Unused password links | Stop working | Stop working |
| Running and waiting ingests | Cancelled | Cancelled |
| Username, password and EDGAR identity | Kept | Erased |
| Can be undone | Yes, with **Enable** | No |

Only administrators can do either. The last administrator cannot be disabled or deleted.

A cancelled ingest removes the filings it has stored so far, as when its user cancels it. It stops after the step it is working on; until then no other ingest starts. Filings from ingests that had finished stay: they belong to everyone.

After **Enable** the user signs in with the same password, and their EDGAR identity is still set. They have to start cancelled ingests again.

### What remains after Delete

- The history of the user's ingests stays, without their name. It belongs to one placeholder, *deleted user*, and only administrators can see it.
- [Tokens](#tokens-for-machine-callers) that a deleted administrator created go on working and are listed as created by *deleted user*. Replace them.
- The API's log names accounts by number only.
- **Backups** still hold what was erased, until they expire. Restoring one brings the account back; delete it again afterwards.

The username is free again. Whoever gets it next has a new account and sees nothing of the old one.

The API's log shows `user_disabled` and `user_deleted` in lines with `SECURITY_AUDIT`: the administrator's number after `account=`, the user's after `target=`, and how many ingests were cancelled.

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

The application encrypts the name and email address of each user's [EDGAR identity](user-guide.md#your-edgar-identity) in the database, on top of the disk encryption, with keys that are themselves locked by one master key, the **column key**. The column key is never in the database, and the API does not start without it.

### Where the column key is kept

`COLUMN_KEY_SOURCE` says where. A change takes effect when the API restarts.

| `COLUMN_KEY_SOURCE` | The key is | `COLUMN_KEY_ID` |
| --- | --- | --- |
| `file` (default) | the file `secrets/column_master_key`, made by `python3 scripts/create_secrets.py` | leave it unset |
| `google-cloud-kms` | a symmetric key for encryption in Google Cloud KMS | `projects/<project>/locations/<location>/keyRings/<ring>/cryptoKeys/<key>` |
| `aws-kms` | a symmetric key for encryption in AWS KMS | the key's ARN, `arn:aws:kms:<region>:<account>:key/<id>`; an alias is refused |
| `azure-key-vault` | an RSA key in Azure Key Vault | `https://<vault>.vault.azure.net/keys/<key>`, without a version |

Choose before the first start. An installation that already runs cannot be moved to another place in this version: the API then refuses to start and says so, and starts again with the earlier setting.

### Use a cloud's key service

The application signs in to the key service as the virtual machine it runs on, so no key or password is stored. Give that machine's identity these permissions on this one key:

| Cloud | Permission |
| --- | --- |
| Google Cloud | the role *Cloud KMS CryptoKey Encrypter/Decrypter* |
| AWS | `kms:Encrypt` and `kms:Decrypt`; the instance's metadata hop limit must be 2, or the container cannot reach the identity |
| Azure | the key permissions *Get*, *Wrap Key* and *Unwrap Key*, for the machine's system-assigned identity |

Automatic rotation in the key service is fine. Never delete a key, or an old version of it, while the application uses it.

The API asks the key service when it starts. If the service is unreachable then, the API does not start; if that happens later, the running API goes on.

### Keep a copy of the key file

With `file`, copy `secrets/column_master_key` to a safe place away from the server, and not beside the backups: whoever has both can read the encrypted values. A backup restored without its column key cannot be read in those places.

### If the column key is lost

The encrypted values are lost with it; everything else in the database is not affected. Create a new key, remove the data keys that nobody can unlock any more, and start the API:

```bash
python3 scripts/create_secrets.py   # makes the missing file
docker compose exec postgres psql -U postgres -d sec_semantic -c "DELETE FROM data_keys"
docker compose up -d --force-recreate api nginx
```

Do this only if no copy of the key exists. It cannot be undone.

Every user then has to enter their EDGAR identity again on their account page; until they do, they cannot ingest filings. **Users** still shows the old ones as set.

### If the API does not start

| The log says | Do |
| --- | --- |
| `COLUMN_KEY_FILE names a file that cannot be read` | Run `python3 scripts/create_secrets.py`; after an update the file may be missing |
| `Data key 1 cannot be unlocked with the configured column key` | The key is not the one this database was used with, or the key service refused; the line ends with its error code. Put the right key back |
| `Data key 1 is locked by file, but COLUMN_KEY_SOURCE is ...` | Set `COLUMN_KEY_SOURCE` back to the one named first |
| `aws-kms could not ...` (or another service) | Check the machine's permissions on the key and its way to the service |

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
