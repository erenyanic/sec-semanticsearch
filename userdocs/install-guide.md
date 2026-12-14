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

The `migrate` job runs before the application at every start. It creates the roles if they are missing and takes back any right on the database that was granted to them by hand. The application refuses to start if its role has administrative or schema rights.

Each role's password is a file, and each container gets only the files it needs: the superuser's and the owner's passwords never reach the application.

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

## Expected capacity

## Private cloud
