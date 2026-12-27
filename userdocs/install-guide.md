# Install guide

## Requirements

### Hardware and GPU driver

### Disk encryption

The disk that holds PostgreSQL's data must be encrypted. PostgreSQL does not encrypt its own files, and the application does not do it for you: anyone who can read the disk can read everything in the database.

- On your own server, encrypt the volume below the container engine's data folder, for example with LUKS. The bundled PostgreSQL keeps its data in the `postgres_data` volume.
- With an external PostgreSQL, the same applies to that server's disk. In a cloud, use the provider's encrypted database storage.

### PostgreSQL

PostgreSQL 18 and 19 are supported. The stack brings its own server, which no other machine can reach: it has no published port and sits on an internal network.

The application uses three database roles and never runs as a superuser:

| Role | Used by | May |
|---|---|---|
| `sec_semantic_owner` | the `migrate` job only | change the schema |
| `sec_semantic_app` | the application | read and change data, not the schema |
| `sec_semantic_maintenance` | retention and clean-up | read and change data, not the schema |

Two one-shot jobs run before the application at every start. The `db-roles` job, the only one that gets the PostgreSQL superuser's password, creates the roles if they are missing, sets their passwords and takes back any right on the database that was granted to them by hand. Then the `migrate` job brings the schema to the release's version, as the owner role, with only that role's password. Only one of each runs at a time, and `migrate` stops at the first schema change that fails, without starting the application. The application refuses to start if its role has administrative or schema rights, or if the schema is not at the version of the release it belongs to.

Schema changes only go forward. To go back to an earlier release after an upgrade, restore the backup taken before the upgrade; each release's notes say whether its schema change can be rolled back.

Each role's password is a file, and each container gets only the files it needs: the superuser's and the owner's passwords never reach the application.

`python3 scripts/create_secrets.py` makes these files, and `secrets/column_master_key`, the key for single encrypted values in the database. The application does not start without it, and it cannot be made again: keep a copy ([operations guide](operations-guide.md#keys-and-the-key-kit), which also says how to use a cloud's key service instead).

After changing a role's password file, apply it and restart what uses it; nginx is restarted too, because it would otherwise keep the application's old address and answer `502`:

```bash
docker compose up -d --force-recreate db-roles migrate api nginx
```

### Container engines

## Verifying the release

## Installing

## Profiles

## Network

### Outbound allow-list

### Proxy and company certificates

### Address ranges

## HTTPS and certificates

## Model weights

### Online download

### Offline import

## Running without a GPU

## Creating the first administrator

A new installation answers nothing but its health check until an administrator exists. Create the first one on the server:

```bash
docker compose exec api sec-search account create-first-admin jane --url http://localhost
```

The command prints a link. Open it and choose a password of at least 15 characters. The link works once and for 72 hours, and whoever opens it first becomes the administrator, so do not share it. `--url` is the address users open the application at.

If the link is lost or expires, run the command again; the earlier link then stops working. Once an administrator has set a password, the command refuses to run, and administrators invite everyone else under **Users**.

Create at least two administrators: a forgotten password is reset by another administrator. If no administrator can sign in, print a link on the server:

```bash
docker compose exec api sec-search account reset-password jane --url http://localhost
```

It works for any active account and does not change its role. The current password works until the link is used; using it signs the account out everywhere. Anyone who can run commands on the server can do this, so limit who has access to it.

Until this version serves HTTPS, signing in works only on the server itself, at `http://localhost`: browsers refuse the session cookie over plain HTTP from any other address.

## Expected capacity

## Private cloud
